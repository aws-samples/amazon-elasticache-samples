"""The verify task reads every primary-key type back (ECDL 0.2.42).

A cache key holds the chunk column's value as the CDC encoding writes it
(cdc_values), not as SQL holds it: a MySQL DATE is epoch days, a SQL Server
datetime2(7) epoch nanoseconds. verify used int(text) to look a key up in the
source, which failed the table ("Operand type clash: datetime2 is incompatible
with numeric"), matched no row on MySQL (a false "should be gone"), or skipped
the key.

A. cdc_values.decode_key_text over every key type of the four engines: a real
   source value, encoded as the loader encodes it, decodes back to that value
   (re-encoding to the same text); types that cannot be read back, and text
   that does not round-trip, are UNDECODABLE.
B. Whole verify.main() runs over a source that compares values the way SQL
   does (a type clash raises, or on MySQL a date compared with a number matches
   nothing) and an in-memory cache filled as the loader fills it.
C. One key whose lookup fails is counted in unchecked_keys; the rest are checked.
D. A table keyed by a non-integer column is sampled at several points.
"""
import contextlib
import datetime
import decimal
import io
import json
import os
import random
import re
import sys
import unittest
import uuid
from unittest import mock

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.dirname(HERE))
import bulk_loader as bl  # noqa: E402
import cdc_values  # noqa: E402
import verify  # noqa: E402

D = decimal.Decimal
DT = datetime.datetime
DAY = datetime.date
UTC = datetime.timezone.utc
U = cdc_values.UNDECODABLE


# ── catalogue entries shaped as each adapter's column_types() returns them ──

def col(engine, type_, name=None, **kw):
    if engine == 'mysql':
        c = {'name': name or 'k', 'type': type_, 'precision': None, 'scale': None,
             'column_type': type_, 'nullable': 'NO'}
    elif engine == 'postgresql':
        c = {'name': name or 'k', 'type': type_, 'precision': None, 'scale': None,
             'udt': type_, 'length': None, 'nullable': 'NO', 'typmod': -1,
             'generated': False, 'enum_array': False}
    elif engine == 'sqlserver':
        c = {'name': name or 'k', 'type': type_, 'scale': 0, 'precision': None}
    else:
        c = {'name': name or 'K', 'type': type_, 'precision': None, 'scale': None}
    c.update(kw)
    if engine == 'sqlserver' and 'as_text' not in kw:
        c['as_text'] = cdc_values.sqlserver_text_column(c)
    if engine == 'oracle' and 'as_text' not in kw:
        c['as_text'] = cdc_values.oracle_text_column(c)
    return c


def encode_one(engine, column, value):
    """The key text the loader writes for this value (row_encoder, as load does)."""
    return cdc_values.row_encoder(engine, [column])({column['name']: value})[column['name']]


def formatter(engine, column):
    return cdc_values.column_formatters(engine, [column]).get(column['name']) or cdc_values.text


UID1 = uuid.UUID('6f9619ff-8b86-d011-b42d-00c04fc964ff')
UID2 = uuid.UUID('0b8e6a3c-1d2e-4f50-9a6b-7c8d9e0f1a2b')
PG_UID1, PG_UID2 = str(UID2), str(UID1)          # psycopg2 returns uuid as str

# (label, engine, column, driver values, the decoded value expected for a value)
DECODABLE = [
    # MySQL
    ('my tinyint', 'mysql', col('mysql', 'tinyint', column_type='tinyint(4)', scale=0), [-128, 0, 127], None),
    ('my int', 'mysql', col('mysql', 'int', column_type='int(11)', scale=0),
     [-2147483648, -5, 0, 7, 2147483647], None),
    ('my bigint', 'mysql', col('mysql', 'bigint', column_type='bigint(20)', scale=0),
     [-9223372036854775808, 0, 9223372036854775807], None),
    ('my bigint unsigned', 'mysql', col('mysql', 'bigint', column_type='bigint unsigned', scale=0),
     [0, 2 ** 63, 18446744073709551615], None),
    ('my year', 'mysql', col('mysql', 'year', column_type='year'), [1901, 2024, 2155], None),
    ('my decimal(8,1)', 'mysql', col('mysql', 'decimal', column_type='decimal(8,1)', scale=1),
     [D('-1234567.0'), D('0.0'), D('2.5'), D('10.0')], None),
    ('my varchar', 'mysql', col('mysql', 'varchar', column_type='varchar(40)'),
     ['00123', '123', 'a:b', 'h\u00e9llo \u2713', 'x y', '-0'], None),
    ('my char', 'mysql', col('mysql', 'char', column_type='char(4)'), ['AB', 'CD'], None),
    ('my enum', 'mysql', col('mysql', 'enum', column_type="enum('a','b','c')"), ['a', 'b', 'c'], None),
    ('my set', 'mysql', col('mysql', 'set', column_type="set('a','b')"), ['a', 'a,b', 'b'], None),
    ('my date', 'mysql', col('mysql', 'date'),
     [DAY(1969, 12, 31), DAY(1970, 1, 1), DAY(2024, 1, 1), DAY(2024, 2, 29)], None),
    ('my datetime(0)', 'mysql', col('mysql', 'datetime', precision=0),
     [DT(1969, 12, 31, 23, 59, 59), DT(2024, 1, 1, 10, 30, 5)], None),
    ('my datetime(3)', 'mysql', col('mysql', 'datetime', column_type='datetime(3)', precision=3),
     [DT(1969, 12, 31, 23, 59, 59, 999000), DT(2024, 1, 1, 0, 0, 0, 123000)], None),
    ('my datetime(6)', 'mysql', col('mysql', 'datetime', column_type='datetime(6)', precision=6),
     [DT(1969, 12, 31, 23, 59, 59, 999999), DT(2024, 1, 1, 0, 0, 0, 123456)], None),
    # PostgreSQL
    ('pg smallint', 'postgresql', col('postgresql', 'smallint', udt='int2'), [-32768, 0, 32767], None),
    ('pg integer', 'postgresql', col('postgresql', 'integer', udt='int4'), [-2147483648, 5, 2147483647], None),
    ('pg bigint', 'postgresql', col('postgresql', 'bigint', udt='int8'),
     [-9223372036854775808, 0, 9223372036854775807], None),
    ('pg numeric(10,2)', 'postgresql', col('postgresql', 'numeric', scale=2),
     [D('-0.50'), D('3.14'), D('100.00')], None),
    ('pg numeric', 'postgresql', col('postgresql', 'numeric'), [D('2.5'), D('3'), D('-0.001')], None),
    ('pg text', 'postgresql', col('postgresql', 'text'), ['00123', '123', 'a:b', '\u00fcn\u00ef'], None),
    ('pg varchar', 'postgresql', col('postgresql', 'character varying', udt='varchar'), ['00123', 'b'], None),
    ('pg citext', 'postgresql', col('postgresql', 'USER-DEFINED', udt='citext'), ['Alpha', 'beta'], None),
    ('pg uuid', 'postgresql', col('postgresql', 'uuid'), [PG_UID1, PG_UID2], None),
    ('pg enum', 'postgresql', col('postgresql', 'USER-DEFINED', udt='mood'), ['happy', 'sad'], None),
    ('pg date', 'postgresql', col('postgresql', 'date'), [DAY(1969, 12, 31), DAY(2024, 1, 1)], None),
    ('pg timestamp(3)', 'postgresql',
     col('postgresql', 'timestamp without time zone', udt='timestamp', precision=3),
     [DT(1969, 12, 31, 23, 59, 59, 999000), DT(2024, 1, 1, 0, 0, 0, 123000)], None),
    ('pg timestamp(6)', 'postgresql',
     col('postgresql', 'timestamp without time zone', udt='timestamp', precision=6),
     [DT(1969, 12, 31, 23, 59, 59, 999999), DT(2024, 1, 1, 0, 0, 0, 123456)], None),
    # SQL Server
    ('ms tinyint', 'sqlserver', col('sqlserver', 'tinyint'), [0, 255], None),
    ('ms int', 'sqlserver', col('sqlserver', 'int'), [-2147483648, 7, 2147483647], None),
    ('ms bigint', 'sqlserver', col('sqlserver', 'bigint'), [-9223372036854775808, 9223372036854775807], None),
    ('ms decimal(10,2)', 'sqlserver', col('sqlserver', 'decimal', scale=2), [D('12.50'), D('-3.00')], None),
    ('ms nvarchar', 'sqlserver', col('sqlserver', 'nvarchar'), ['\u00f1and\u00fa', 'a:b'], None),
    ('ms varchar', 'sqlserver', col('sqlserver', 'varchar'), ['00123', '123'], None),
    ('ms uniqueidentifier', 'sqlserver', col('sqlserver', 'uniqueidentifier'), [UID1, UID2],
     lambda v: str(v).upper()),
    ('ms date', 'sqlserver', col('sqlserver', 'date'), [DAY(1969, 12, 31), DAY(2024, 1, 1)], None),
    ('ms datetime', 'sqlserver', col('sqlserver', 'datetime', scale=3),
     [DT(2024, 1, 1, 10, 0, 0, 3000), DT(1969, 12, 31, 23, 59, 59, 997000)], None),
    ('ms smalldatetime', 'sqlserver', col('sqlserver', 'smalldatetime'),
     [DT(2024, 1, 1, 10, 30), DT(1960, 1, 1)], None),
    ('ms datetime2(3)', 'sqlserver', col('sqlserver', 'datetime2', scale=3, precision=3),
     [DT(2024, 1, 1, 0, 0, 0, 123000), DT(1969, 12, 31, 23, 59, 59, 999000)], None),
    ('ms datetime2(7) as_text', 'sqlserver', col('sqlserver', 'datetime2', scale=7, precision=7),
     ['2024-01-01 00:00:00.0000001', '2024-03-05 06:07:08.1234567', '1969-12-31 23:59:59.9999999',
      '2024-01-01 00:00:00.0000000'], None),
    ('ms datetime2(5) as_text', 'sqlserver', col('sqlserver', 'datetime2', scale=5, precision=5),
     ['2024-03-05 06:07:08.12345'], None),
    # Oracle
    ('ora NUMBER(10,0)', 'oracle', col('oracle', 'NUMBER', precision=10, scale=0), [-1, 0, 42, 9999999999], None),
    ('ora NUMBER', 'oracle', col('oracle', 'NUMBER'), [D('2.5'), D('-7'), D('0.001')], None),
    ('ora VARCHAR2', 'oracle', col('oracle', 'VARCHAR2'), ['00123', 'abc', 'a:b'], None),
    ('ora CHAR', 'oracle', col('oracle', 'CHAR'), ['AB  ', 'CD  '], None),
    ('ora DATE', 'oracle', col('oracle', 'DATE'), [DT(2024, 1, 1, 10, 0, 0), DT(1969, 12, 31, 23, 59, 59)], None),
    ('ora TIMESTAMP(6)', 'oracle', col('oracle', 'timestamp', precision=6, scale=6),
     [DT(2024, 1, 1, 0, 0, 0, 123456), DT(1969, 12, 31, 23, 59, 59, 999999)], None),
    # Keys whose text is not the SQL value but reads back exactly.
    ('my bit(1)', 'mysql', col('mysql', 'bit', column_type='bit(1)'), [b'\x00', b'\x01'], None),
    ('my binary', 'mysql', col('mysql', 'binary', column_type='binary(4)'), [b'\x00\x01\x02\x03'], None),
    ('my varbinary', 'mysql', col('mysql', 'varbinary', column_type='varbinary(8)'), [b'ab', b'12'], None),
    ('my timestamp', 'mysql', col('mysql', 'timestamp', precision=0), [DT(2024, 1, 1, 10, 0, 0)], None),
    ('pg boolean', 'postgresql', col('postgresql', 'boolean', udt='bool'), [True, False], None),
    ('pg bytea', 'postgresql', col('postgresql', 'bytea'), [b'\x00\xff'], None),
    ('pg timestamptz', 'postgresql', col('postgresql', 'timestamp with time zone', udt='timestamptz', precision=6),
     [DT(2024, 1, 1, 10, 0, tzinfo=UTC)], None),
    ('ms bit', 'sqlserver', col('sqlserver', 'bit'), [True, False], None),
    ('ms varbinary', 'sqlserver', col('sqlserver', 'varbinary'), [b'\x01\x02'], None),
    ('ora RAW', 'oracle', col('oracle', 'RAW'), [b'\x01\x02'], None),
]

UNDECODABLE_CASES = [
    ('my float', 'mysql', col('mysql', 'float'), [1.5, 2.0]),
    ('my double', 'mysql', col('mysql', 'double'), [2.25, 7.0]),
    ('pg time', 'postgresql', col('postgresql', 'time without time zone', udt='time', precision=6),
     [datetime.time(10, 0, 0)]),
    ('pg interval', 'postgresql', col('postgresql', 'interval'), ['1 day']),
    ('pg inet', 'postgresql', col('postgresql', 'inet'), ['10.0.0.1']),
    ('pg hstore', 'postgresql', col('postgresql', 'USER-DEFINED', udt='hstore'), ['"a"=>"1"']),
    ('ms datetimeoffset as_text', 'sqlserver', col('sqlserver', 'datetimeoffset', scale=7, precision=7),
     ['2024-03-05 11:37:08.1234560 +05:30']),
    ('ms time as_text', 'sqlserver', col('sqlserver', 'time', scale=7, precision=7), ['23:59:59.9999999']),
    ('ora TIMESTAMP WITH TIME ZONE', 'oracle', col('oracle', 'timestamp WITH TIME ZONE', precision=6, scale=6),
     ['2024-01-01 00:00:00.000000000 +00:00']),
    ('ora BINARY_DOUBLE', 'oracle', col('oracle', 'BINARY_DOUBLE'), [2.5]),
]


class DecodeMatrixTest(unittest.TestCase):
    """Spec 1: decode_key_text, per engine and key type."""

    def test_every_decodable_type_reads_back_the_source_value(self):
        for label, engine, column, values, expect in DECODABLE:
            for value in values:
                text = encode_one(engine, column, value)
                with self.subTest(label, value=value, text=text):
                    got = cdc_values.decode_key_text(engine, column, text)
                    self.assertIsNot(got, U)
                    want = expect(value) if expect else value
                    self.assertEqual(got, want)
                    self.assertEqual(type(got) is str, type(want) is str)
                    # The decoded value encodes to the key text again.
                    self.assertEqual(formatter(engine, column)(got), text)

    def test_the_values_bind_as_the_column_compares(self):
        dec = cdc_values.decode_key_text
        # Dates and zoneless timestamps are date/datetime objects, never numbers.
        self.assertIs(type(dec('mysql', col('mysql', 'date'), '19723')), DAY)
        self.assertEqual(dec('mysql', col('mysql', 'date'), '19723'), DAY(2024, 1, 1))
        self.assertIs(type(dec('mysql', col('mysql', 'datetime', precision=0), '1704067200000')), DT)
        self.assertEqual(dec('postgresql', col('postgresql', 'date'), '19723'), DAY(2024, 1, 1))
        self.assertEqual(dec('sqlserver', col('sqlserver', 'datetime2', scale=3, precision=3),
                             '1704067200123'), DT(2024, 1, 1, 0, 0, 0, 123000))
        # The live failure: datetime2(7) epoch nanos -> the adapter's own text.
        ms7 = col('sqlserver', 'datetime2', scale=7, precision=7)
        self.assertTrue(ms7['as_text'])
        self.assertEqual(dec('sqlserver', ms7, '1704067200000000100'), '2024-01-01 00:00:00.0000001')
        # Numeric-looking text stays text.
        for engine, c in (('mysql', col('mysql', 'varchar')), ('postgresql', col('postgresql', 'text')),
                          ('sqlserver', col('sqlserver', 'varchar')), ('oracle', col('oracle', 'VARCHAR2'))):
            self.assertEqual(dec(engine, c, '00123'), '00123')
            self.assertIsInstance(dec(engine, c, '00123'), str)
        self.assertEqual(dec('mysql', col('mysql', 'bigint', column_type='bigint unsigned'),
                             '18446744073709551615'), 18446744073709551615)
        self.assertEqual(dec('mysql', col('mysql', 'decimal', scale=1), '2.5'), D('2.5'))
        self.assertIsInstance(dec('oracle', col('oracle', 'NUMBER'), '2.5'), D)
        self.assertEqual(dec('oracle', col('oracle', 'NUMBER', precision=10, scale=0), '42'), 42)
        self.assertIsInstance(dec('oracle', col('oracle', 'NUMBER', precision=10, scale=0), '42'), int)

    def test_types_that_cannot_be_read_back_are_undecodable(self):
        for label, engine, column, values in UNDECODABLE_CASES:
            for value in values:
                text = encode_one(engine, column, value)
                with self.subTest(label, value=value, text=text):
                    self.assertIs(cdc_values.decode_key_text(engine, column, text), U)

    def test_text_that_does_not_round_trip_is_undecodable(self):
        dec = cdc_values.decode_key_text
        ints = [('mysql', col('mysql', 'int', scale=0)), ('mysql', col('mysql', 'year')),
                ('postgresql', col('postgresql', 'integer', udt='int4')),
                ('sqlserver', col('sqlserver', 'bigint')),
                ('oracle', col('oracle', 'NUMBER', precision=10, scale=0))]
        for engine, c in ints:
            for text in ('007', '+5', ' 5', '5 ', '5.0', '-0', '', 'abc', '1e3'):
                with self.subTest(engine=engine, type=c['type'], text=text):
                    self.assertIs(dec(engine, c, text), U)
        dates = [('mysql', col('mysql', 'date')), ('postgresql', col('postgresql', 'date')),
                 ('sqlserver', col('sqlserver', 'date'))]
        for engine, c in dates:
            for text in ('abc', '+19723', '019723', '19723.0', '', ' 19723', '2024-01-01'):
                with self.subTest(engine=engine, type='date', text=text):
                    self.assertIs(dec(engine, c, text), U)
        stamps = [('mysql', col('mysql', 'datetime', precision=3)),
                  ('postgresql', col('postgresql', 'timestamp without time zone', precision=6)),
                  ('sqlserver', col('sqlserver', 'datetime')),
                  ('sqlserver', col('sqlserver', 'datetime2', scale=7, precision=7)),
                  ('oracle', col('oracle', 'DATE'))]
        for engine, c in stamps:
            for text in ('abc', '+1704067200000', '1.5', '', '2024-01-01 00:00:00'):
                with self.subTest(engine=engine, type=c['type'], text=text):
                    self.assertIs(dec(engine, c, text), U)

    def test_decimal_text_the_formatter_would_not_write_is_undecodable(self):
        cases = [('mysql', col('mysql', 'decimal', column_type='decimal(8,1)', scale=1)),
                 ('postgresql', col('postgresql', 'numeric', scale=2)),
                 ('sqlserver', col('sqlserver', 'decimal', scale=2)),
                 ('oracle', col('oracle', 'NUMBER'))]
        tried = 0
        for engine, c in cases:
            fmt = formatter(engine, c)
            for text in ('2', '02.5', '2.5E0', '2.5e0', '+2.5', ' 2.5', '2.5 ', '0002', '-0.0', '1E+2'):
                try:
                    written = fmt(D(text))
                except (decimal.InvalidOperation, ValueError):
                    written = None
                if written == text:
                    continue              # the formatter writes it: a valid key text
                tried += 1
                with self.subTest(engine=engine, text=text, formatter_writes=written):
                    self.assertIs(cdc_values.decode_key_text(engine, c, text), U)
        self.assertGreater(tried, 10)

    def test_nanos_finer_than_a_datetime_are_undecodable(self):
        ora9 = col('oracle', 'timestamp', precision=9, scale=9)
        self.assertIs(cdc_values.decode_key_text('oracle', ora9, '1704067200000000001'), U)
        self.assertEqual(cdc_values.decode_key_text('oracle', ora9, '1704067200000001000'),
                         DT(2024, 1, 1, 0, 0, 0, 1))


# ── a source that compares values as SQL does ─────────────────────────────

class TypeClash(Exception):
    pass


NUMERIC_TYPES = {'tinyint', 'smallint', 'mediumint', 'int', 'integer', 'bigint', 'year', 'decimal',
                 'numeric', 'number', 'int2', 'int4', 'int8', 'oid', 'money', 'smallmoney', 'float',
                 'double', 'real', 'binary_double', 'binary_float'}


class _Table(object):
    def __init__(self, columns, pk, rows):
        self.columns, self.pk, self.rows = columns, list(pk), rows


class BareSource(object):
    """A source adapter over typed rows (as the driver returns them).

    value_rows compares the bound value with the column the way the database
    does. mode 'strict' (PostgreSQL, SQL Server, Oracle): a number bound
    against a date, time, text or uuid column raises a type clash. mode
    'mysql': a date compared with a number matches no row, text compared with
    a number is compared as numbers."""

    def __init__(self, engine, mode=None):
        self.engine = engine
        self.mode = mode or ('mysql' if engine == 'mysql' else 'strict')
        self.tables = {}
        self.value_calls, self.page_calls, self.offset_calls = [], [], []
        self.fail_values, self.fail_page = set(), False

    def add(self, table, columns, pk, rows):
        self.tables[table] = _Table(columns, pk, rows)
        return self

    def __call__(self, cfg):          # verify.main builds the adapter from its config
        return self

    def connect(self):
        pass

    def fold_identifier(self, name):
        return name.upper() if self.engine == 'oracle' else name

    def primary_key(self, table):
        return list(self.tables[table].pk)

    def column_types(self, table):
        return [dict(c) for c in self.tables[table].columns]

    def query_rows(self, sql, params):
        if 'cdc_jobs' in sql:
            return [{'name': 'cdc.x_capture', 'enabled': 1, 'continuous': 1, 'running': 1}]
        if 'fn_cdc_get_max_lsn' in sql:
            return [{'age': 10}]
        return []

    def _keys(self, table, pk):
        return sorted(r[pk] for r in self.tables[table].rows)

    def bounds(self, table, pk):
        keys = self._keys(table, pk)
        return (keys[0], keys[-1]) if keys else (None, None)

    def page(self, table, pk, lo, hi, n):
        self.page_calls.append(lo)
        if self.fail_page:
            raise ConnectionError('connection reset by peer')
        rows = sorted((r for r in self.tables[table].rows if lo <= r[pk] <= hi), key=lambda r: r[pk])
        return [dict(r) for r in rows[:n]]

    def _column(self, table, pk):
        return next(c for c in self.tables[table].columns if c['name'] == pk)

    def value_rows(self, table, pk, value):
        self.value_calls.append(value)
        if value in self.fail_values:
            raise RuntimeError('deadlock victim')
        column = self._column(table, pk)
        return [dict(r) for r in self.tables[table].rows if self._equal(column, r[pk], value)]

    def _equal(self, column, stored, param):
        t = str(column['type']).lower()
        number = isinstance(param, (int, float, D)) and not isinstance(param, bool)
        if t not in NUMERIC_TYPES and number:
            if self.mode == 'mysql':
                if t in ('date', 'datetime', 'timestamp', 'time'):
                    return False
                try:
                    return D(str(stored).strip()) == D(param)
                except decimal.InvalidOperation:
                    return False
            raise TypeClash('Operand type clash: %s is incompatible with numeric' % t)
        if t in NUMERIC_TYPES:
            try:
                return D(str(stored)) == D(str(param))
            except decimal.InvalidOperation:
                raise TypeClash('Conversion failed converting %r to %s' % (param, t))
        if column.get('as_text') and self.engine == 'sqlserver':
            # SQL Server converts a bound string to datetime2 with every digit;
            # pymssql binds a datetime with milliseconds only.
            if isinstance(param, DT):
                want = int(cdc_values.epoch_millis(param)) * 1000000
            else:
                want = cdc_values._ms_epoch_nanos(param)
            return cdc_values._ms_epoch_nanos(stored) == want
        if t in ('uuid', 'uniqueidentifier'):
            try:
                return uuid.UUID(str(stored)) == uuid.UUID(str(param))
            except ValueError:
                raise TypeClash('Conversion failed when converting %r to uniqueidentifier' % (param,))
        if str(column.get('udt') or '').lower() == 'citext':
            return isinstance(param, str) and stored.casefold() == param.casefold()
        return type(stored) is type(param) and stored == param


class SqlSource(BareSource):
    def estimate_rows(self, table):
        return len(self.tables[table].rows)

    def key_at_offset(self, table, pk, lo, offset):
        self.offset_calls.append(offset)
        keys = [k for k in self._keys(table, pk) if k >= lo]
        return keys[offset] if offset < len(keys) else None


class FakeValkey(object):
    """Just what verify reads: HGETALL and SCAN (one call returns every key)."""

    def __init__(self):
        self.hashes = {}

    def hset(self, key, mapping):
        self.hashes.setdefault(key, {}).update(mapping)

    def delete(self, key):
        self.hashes.pop(key, None)

    def hgetall(self, key):
        return {k.encode(): v.encode() for k, v in self.hashes.get(key, {}).items()}

    def scan(self, cursor=0, match='*', count=None, _type=None):
        prefix = re.sub(r'\\(.)', r'\1', match[:-1])
        return 0, [k.encode() for k in sorted(self.hashes) if k.startswith(prefix)]


def value_column(engine):
    return {'mysql': col('mysql', 'varchar', name='v', column_type='varchar(20)'),
            'postgresql': col('postgresql', 'text', name='v'),
            'sqlserver': col('sqlserver', 'nvarchar', name='v'),
            'oracle': col('oracle', 'VARCHAR2', name='V')}[engine]


def names(engine):
    return ('K', 'V') if engine == 'oracle' else ('k', 'v')


def typed_rows(engine, values):
    k, v = names(engine)
    return [{k: value, v: 'v%d' % i} for i, value in enumerate(values)]


def fill(vk, engine, columns, key_columns, rows, prefix='t:'):
    """Write rows as the loader writes them: encode(), keyed by sink_pk()."""
    encode = bl.make_encoder(engine, columns)
    for row in rows:
        fields = encode(row)
        vk.hset(prefix + bl.sink_pk(fields, key_columns), mapping=fields)


def cache_key(engine, columns, key_columns, row, prefix='t:'):
    return prefix + bl.sink_pk(bl.make_encoder(engine, columns)(row), key_columns)


class _Verify(unittest.TestCase):
    def setUp(self):
        for name, value in (('SOURCE_ROWS', 150), ('CACHE_KEYS', 1000), ('WINDOWS', 3), ('RECHECK', [0])):
            patcher = mock.patch.object(verify, name, value)
            patcher.start()
            self.addCleanup(patcher.stop)
        patcher = mock.patch.dict(os.environ, {'SOURCE_TLS': 'false'})
        patcher.start()
        self.addCleanup(patcher.stop)

    def run_main(self, engine, source, vk, tables=('t',)):
        env = {'SOURCE_ENGINE': engine, 'TABLES': ','.join(tables),
               'SOURCE_TABLES': ','.join(tables), 'SOURCE_TLS': 'false'}
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            code = verify.main(env=env, adapters={engine: source}, target=vk,
                               sleep=lambda s: None, rng=random.Random(11))
        self.assertEqual(code, 0)
        records = [json.loads(l) for l in out.getvalue().splitlines() if l.startswith('{')]
        by_table = {r['table']: r for r in records if r.get('ecdl_verify') == 'table'}
        run = [r for r in records if r.get('ecdl_verify') == 'run']
        self.assertEqual(len(run), 1, out.getvalue())
        return by_table, run[0], out.getvalue()

    def setup_table(self, engine, key_column, values, mode=None, source_cls=SqlSource):
        columns = [key_column, value_column(engine)]
        rows = typed_rows(engine, values)
        source = source_cls(engine, mode).add('t', columns, [key_column['name']], rows)
        vk = FakeValkey()
        fill(vk, engine, columns, [key_column['name']], rows)
        return source, vk, columns, rows

    def assert_clean(self, found, out, n, unchecked_keys=0):
        self.assertNotIn('could not be checked', out)
        self.assertNotIn('unchecked', found, out)
        self.assertEqual((found['missing'], found['different'], found['extra']), (0, 0, 0), out)
        self.assertEqual(found['unchecked_keys'], unchecked_keys, out)
        # Every source row, plus every cache key that could be looked up.
        self.assertEqual(found['checked'], 2 * n - unchecked_keys, out)
        self.assertGreater(found['checked'], 0)


class FullRunEveryKeyTypeTest(_Verify):
    """Spec 2: a correctly filled cache reports nothing, for every key type."""

    def test_a_correct_cache_of_every_decodable_key_type(self):
        for label, engine, key_column, values, _ in DECODABLE:
            with self.subTest(label):
                source, vk, _, rows = self.setup_table(engine, key_column, values)
                found, run, out = self.run_main(engine, source, vk)
                self.assert_clean(found['t'], out, len(rows))
                # Each cache key was looked up in the source.
                self.assertEqual(len(source.value_calls), len(rows), out)
                self.assertEqual(run['unchecked_keys'], 0)
                self.assertEqual(run['unchecked'], 0)

    def test_undecodable_keys_are_counted_and_not_errors(self):
        for label, engine, key_column, values in UNDECODABLE_CASES:
            with self.subTest(label):
                source, vk, _, rows = self.setup_table(engine, key_column, values)
                found, run, out = self.run_main(engine, source, vk)
                self.assert_clean(found['t'], out, len(rows), unchecked_keys=len(rows))
                self.assertEqual(source.value_calls, [], 'an undecodable key is not looked up')
                self.assertEqual(run['unchecked_keys'], len(rows))
                self.assertEqual(run['unchecked'], 0)


class RegressionTest(_Verify):
    """The failures the spec names."""

    def test_sqlserver_datetime2_7_key_is_looked_up_by_its_text(self):
        values = ['2024-01-01 00:00:00.0000001', '2024-01-01 00:00:00.0000002',
                  '2024-03-05 06:07:08.1234567', '1969-12-31 23:59:59.9999999']
        key = col('sqlserver', 'datetime2', scale=7, precision=7)
        source, vk, _, rows = self.setup_table('sqlserver', key, values)
        self.assertIn('t:1704067200000000100', vk.hashes)
        found, run, out = self.run_main('sqlserver', source, vk)
        self.assertNotIn('Operand type clash', out)
        self.assert_clean(found['t'], out, len(rows))
        self.assertEqual(sorted(source.value_calls), sorted(values))
        self.assertTrue(all(isinstance(v, str) for v in source.value_calls), source.value_calls)

    def test_mysql_date_and_datetime_keys_are_not_reported_as_extra(self):
        for key, values in ((col('mysql', 'date'), [DAY(2024, 1, 1), DAY(2024, 1, 2), DAY(1969, 12, 31)]),
                            (col('mysql', 'datetime', precision=0),
                             [DT(2024, 1, 1, 10, 0, 0), DT(2024, 1, 1, 10, 0, 1)]),
                            (col('mysql', 'datetime', precision=6), [DT(2024, 1, 1, 0, 0, 0, 1)])):
            with self.subTest(key['type'], precision=key['precision']):
                source, vk, _, rows = self.setup_table('mysql', key, values, mode='mysql')
                found, _, out = self.run_main('mysql', source, vk)
                self.assertNotIn('should be gone', out)
                self.assert_clean(found['t'], out, len(rows))
                self.assertEqual(sorted(source.value_calls), sorted(values))
                self.assertTrue(all(type(v) is type(values[0]) for v in source.value_calls))

    def test_numeric_looking_varchar_is_looked_up_as_text(self):
        for engine, key in (('mysql', col('mysql', 'varchar')), ('postgresql', col('postgresql', 'text')),
                            ('sqlserver', col('sqlserver', 'varchar')), ('oracle', col('oracle', 'VARCHAR2'))):
            with self.subTest(engine):
                source, vk, _, rows = self.setup_table(engine, key, ['00123', '123', 'abc'])
                found, _, out = self.run_main(engine, source, vk)
                self.assert_clean(found['t'], out, len(rows))
                self.assertIn('00123', source.value_calls)
                self.assertTrue(all(isinstance(v, str) for v in source.value_calls), source.value_calls)

    def test_enum_and_uuid_keys_are_checked_both_ways(self):
        cases = [('mysql', col('mysql', 'enum', column_type="enum('a','b')"), ['a', 'b']),
                 ('postgresql', col('postgresql', 'USER-DEFINED', udt='mood'), ['happy', 'sad']),
                 ('postgresql', col('postgresql', 'uuid'), [PG_UID1, PG_UID2]),
                 ('sqlserver', col('sqlserver', 'uniqueidentifier'), [UID1, UID2])]
        for engine, key, values in cases:
            with self.subTest(engine, type=key['type']):
                source, vk, _, rows = self.setup_table(engine, key, values)
                found, _, out = self.run_main(engine, source, vk)
                self.assert_clean(found['t'], out, len(rows))
                self.assertEqual(len(source.value_calls), len(values))

    def test_float_and_interval_keys_are_unchecked_keys(self):
        for engine, key, values in (('mysql', col('mysql', 'float'), [1.5, 2.0]),
                                    ('postgresql', col('postgresql', 'interval'), ['1 day', '2 days']),
                                    ('oracle', col('oracle', 'BINARY_DOUBLE'), [2.5, 3.5])):
            with self.subTest(engine, type=key['type']):
                source, vk, _, rows = self.setup_table(engine, key, values)
                found, run, out = self.run_main(engine, source, vk)
                self.assert_clean(found['t'], out, len(rows), unchecked_keys=len(rows))
                self.assertEqual(run['unchecked_keys'], len(rows))

    def test_a_deleted_source_row_is_still_extra(self):
        cases = [('mysql', col('mysql', 'date'), [DAY(2024, 1, 1), DAY(2024, 1, 3)], DAY(2024, 1, 2)),
                 ('postgresql', col('postgresql', 'date'), [DAY(2024, 1, 1), DAY(2024, 1, 3)], DAY(2024, 1, 2)),
                 ('sqlserver', col('sqlserver', 'date'), [DAY(2024, 1, 1)], DAY(2023, 1, 1)),
                 ('mysql', col('mysql', 'varchar'), ['00123', 'b'], '123'),
                 ('postgresql', col('postgresql', 'text'), ['00123'], '0123'),
                 ('sqlserver', col('sqlserver', 'varchar'), ['00123'], '123'),
                 ('oracle', col('oracle', 'VARCHAR2'), ['00123'], 'zz'),
                 ('sqlserver', col('sqlserver', 'datetime2', scale=7, precision=7),
                  ['2024-01-01 00:00:00.0000001'], '2024-01-01 00:00:00.0000002')]
        for engine, key, values, gone in cases:
            with self.subTest(engine, type=key['type'], gone=gone):
                source, vk, columns, rows = self.setup_table(engine, key, values)
                k, v = names(engine)
                dead = {k: gone, v: 'deleted'}
                dead_key = cache_key(engine, columns, [k], dead)
                vk.hset(dead_key, mapping=bl.make_encoder(engine, columns)(dead))
                found, _, out = self.run_main(engine, source, vk)
                t = found['t']
                self.assertNotIn('could not be checked', out)
                self.assertEqual((t['missing'], t['different'], t['extra']), (0, 0, 1), out)
                self.assertIn('{} extra'.format(dead_key), out)
                self.assertEqual(t['unchecked_keys'], 0, out)

    def test_a_row_missing_from_the_cache_is_still_missing(self):
        cases = [('mysql', col('mysql', 'date'), [DAY(2024, 1, 1), DAY(2024, 1, 2)]),
                 ('postgresql', col('postgresql', 'text'), ['00123', 'b']),
                 ('sqlserver', col('sqlserver', 'datetime2', scale=7, precision=7),
                  ['2024-01-01 00:00:00.0000001', '2024-01-01 00:00:00.0000002']),
                 ('oracle', col('oracle', 'DATE'), [DT(2024, 1, 1), DT(2024, 1, 2)])]
        for engine, key, values in cases:
            with self.subTest(engine, type=key['type']):
                source, vk, columns, rows = self.setup_table(engine, key, values)
                lost = cache_key(engine, columns, [key['name']], rows[0])
                vk.delete(lost)
                found, _, out = self.run_main(engine, source, vk)
                t = found['t']
                self.assertEqual((t['missing'], t['different'], t['extra']), (1, 0, 0), out)
                self.assertIn('{} missing'.format(lost), out)

    def test_a_stale_value_under_a_date_key_is_different(self):
        source, vk, columns, rows = self.setup_table('postgresql', col('postgresql', 'date'),
                                                     [DAY(2024, 1, 1), DAY(2024, 1, 2)])
        stale = cache_key('postgresql', columns, ['k'], rows[1])
        vk.hset(stale, mapping={'v': 'stale'})
        found, _, out = self.run_main('postgresql', source, vk)
        self.assertEqual((found['t']['missing'], found['t']['different'], found['t']['extra']), (0, 1, 0), out)

    def test_a_composite_key_led_by_a_date(self):
        columns = [col('mysql', 'date', name='d'), col('mysql', 'int', name='n', scale=0),
                   value_column('mysql')]
        rows = [{'d': DAY(2024, 1, day), 'n': n, 'v': 'v%d%d' % (day, n)}
                for day in (1, 2, 3) for n in (1, 2)]
        source = SqlSource('mysql').add('t', columns, ['d', 'n'], rows)
        vk = FakeValkey()
        fill(vk, 'mysql', columns, ['d', 'n'], rows)
        dead = {'d': DAY(2024, 1, 2), 'n': 9, 'v': 'x'}
        dead_key = cache_key('mysql', columns, ['d', 'n'], dead)
        vk.hset(dead_key, mapping=bl.make_encoder('mysql', columns)(dead))
        self.assertEqual(dead_key, 't:19724:9')
        found, _, out = self.run_main('mysql', source, vk)
        t = found['t']
        self.assertEqual((t['missing'], t['different'], t['extra']), (0, 0, 1), out)
        self.assertEqual(t['unchecked_keys'], 0, out)
        self.assertEqual(t['checked'], 2 * len(rows) + 1, out)
        self.assertTrue(all(type(v) is DAY for v in source.value_calls), source.value_calls)


class PerKeyIsolationTest(_Verify):
    """Spec 2: a key whose lookup raises is counted, not fatal to the table."""

    def test_one_failing_lookup_leaves_the_others_checked(self):
        key = col('mysql', 'varchar')
        values = ['k%02d' % i for i in range(10)]
        source, vk, _, rows = self.setup_table('mysql', key, values)
        source.fail_values = {'k03'}
        found, run, out = self.run_main('mysql', source, vk)
        t = found['t']
        self.assertNotIn('could not be checked', out)
        self.assertNotIn('unchecked', t, out)
        self.assertEqual(t['unchecked_keys'], 1, out)
        self.assertEqual(t['checked'], 2 * len(rows) - 1, out)
        self.assertEqual((t['missing'], t['different'], t['extra']), (0, 0, 0), out)
        self.assertEqual(sorted(source.value_calls), values, 'every other key was still looked up')
        self.assertEqual((run['unchecked_keys'], run['unchecked']), (1, 0), out)

    def test_unchecked_keys_add_up_over_tables(self):
        text_key = col('mysql', 'varchar')
        float_key = col('mysql', 'float')
        a_cols, b_cols = [text_key, value_column('mysql')], [float_key, value_column('mysql')]
        a_rows = typed_rows('mysql', ['x', 'y', 'z'])
        b_rows = typed_rows('mysql', [1.5, 2.5])
        source = SqlSource('mysql').add('a', a_cols, ['k'], a_rows).add('b', b_cols, ['k'], b_rows)
        source.fail_values = {'y'}
        vk = FakeValkey()
        fill(vk, 'mysql', a_cols, ['k'], a_rows, prefix='a:')
        fill(vk, 'mysql', b_cols, ['k'], b_rows, prefix='b:')
        found, run, out = self.run_main('mysql', source, vk, tables=('a', 'b'))
        self.assertEqual(found['a']['unchecked_keys'], 1, out)
        self.assertEqual(found['b']['unchecked_keys'], 2, out)
        self.assertEqual(run['unchecked_keys'], 3, out)
        self.assertEqual(run['unchecked'], 0, out)
        self.assertEqual(run['checked'], found['a']['checked'] + found['b']['checked'])
        self.assertEqual((run['missing'], run['different'], run['extra']), (0, 0, 0), out)

    def test_a_lookup_that_fails_on_the_recheck_is_not_reported(self):
        source, vk, columns, rows = self.setup_table('postgresql', col('postgresql', 'date'),
                                                     [DAY(2024, 1, 1)])
        dead = {'k': DAY(2024, 1, 5), 'v': 'x'}
        vk.hset(cache_key('postgresql', columns, ['k'], dead),
                mapping=bl.make_encoder('postgresql', columns)(dead))
        calls = []
        plain = source.value_rows

        def first_then_fail(table, pk, value):
            calls.append(value)
            if value == DAY(2024, 1, 5) and len([c for c in calls if c == value]) > 1:
                raise ConnectionError('connection reset by peer')
            return plain(table, pk, value)
        source.value_rows = first_then_fail
        found, run, out = self.run_main('postgresql', source, vk)
        t = found['t']
        self.assertNotIn('could not be checked', out)
        self.assertEqual(t['extra'], 0, out)
        self.assertEqual(t['unchecked_keys'], 1, out)
        self.assertEqual(run['unchecked_keys'], 1, out)

    def test_a_failing_source_sample_still_fails_the_table(self):
        source, vk, _, _ = self.setup_table('mysql', col('mysql', 'date'), [DAY(2024, 1, 1)])
        source.fail_page = True
        found, run, out = self.run_main('mysql', source, vk)
        self.assertIn('table t could not be checked', out)
        self.assertEqual(found['t'].get('unchecked'), 1, out)
        self.assertEqual(run['unchecked'], 1, out)


class ChunkValueOfKeyTest(unittest.TestCase):
    def check(self, source, table='t'):
        check = verify.TableCheck(source, FakeValkey(), source.engine, table, table, table + ':', None)
        with contextlib.redirect_stdout(io.StringIO()):
            check.prepare()
        return check

    def test_the_chunk_column_entry_is_matched_case_insensitively(self):
        source = SqlSource('mysql').add('t', [col('mysql', 'date', name='Day'), value_column('mysql')],
                                        ['day'], [])
        check = self.check(source)
        self.assertEqual(check.pk_column['name'], 'Day')
        self.assertEqual(check.chunk_value_of_key('t:19723'), DAY(2024, 1, 1))
        self.assertIsNone(check.chunk_value_of_key('t:abc'))

    def test_without_a_catalogue_the_key_is_an_integer(self):
        source = SqlSource('mysql').add('t', [], ['id'], [])      # column_types() -> []
        check = self.check(source)
        self.assertIsNone(check.pk_column)
        self.assertEqual(check.chunk_value_of_key('t:5'), 5)
        self.assertIsNone(check.chunk_value_of_key('t:abc'))

    def test_a_catalogue_without_the_chunk_column(self):
        source = SqlSource('mysql').add('t', [value_column('mysql')], ['id'], [])
        check = self.check(source)
        self.assertIsNone(check.pk_column)
        self.assertEqual(check.chunk_value_of_key('t:5'), 5)

    def test_undecodable_is_none(self):
        source = SqlSource('mysql').add('t', [col('mysql', 'float')], ['k'], [])
        self.assertIsNone(self.check(source).chunk_value_of_key('t:1.5'))


# ── sampling a table keyed by a non-integer column ────────────────────────

class Recording(random.Random):
    """random.Random that logs randint calls, or answers with `forced` values."""

    def __init__(self, seed=0, forced=None):
        super(Recording, self).__init__(seed)
        self.calls, self.forced = [], list(forced or [])

    def randint(self, a, b):
        value = self.forced.pop(0) if self.forced else super(Recording, self).randint(a, b)
        self.calls.append((a, b, value))
        return value


class SamplingTest(unittest.TestCase):
    N = 1000

    def setUp(self):
        for name, value in (('SOURCE_ROWS', 150), ('WINDOWS', 3)):
            patcher = mock.patch.object(verify, name, value)
            patcher.start()
            self.addCleanup(patcher.stop)

    def check(self, source, rng):
        check = verify.TableCheck(source, FakeValkey(), source.engine, 't', 't', 't:', None, rng=rng)
        with contextlib.redirect_stdout(io.StringIO()):
            check.prepare()
        return check

    def text_source(self, cls=SqlSource):
        values = ['k%04d' % i for i in range(self.N)]
        return cls('mysql').add('t', [col('mysql', 'varchar'), value_column('mysql')], ['k'],
                                typed_rows('mysql', values))

    def date_source(self):
        values = [DAY(2020, 1, 1) + datetime.timedelta(days=i) for i in range(self.N)]
        return SqlSource('postgresql').add('t', [col('postgresql', 'date'), value_column('postgresql')],
                                           ['k'], typed_rows('postgresql', values))

    def test_non_integer_keys_are_sampled_in_several_windows(self):
        for make in (self.text_source, self.date_source):
            with self.subTest(make.__name__):
                source, rng = make(), Recording(5)
                got = self.check(source, rng).source_sample()
                per = verify.SOURCE_ROWS // verify.WINDOWS
                self.assertEqual(len(source.page_calls), verify.WINDOWS)
                self.assertEqual(source.page_calls[0], source.bounds('t', 'k')[0], 'the first at lo')
                self.assertEqual(len(source.offset_calls), verify.WINDOWS - 1)
                self.assertEqual([c for c in rng.calls if c[:2] == (1, self.N - 1)],
                                 [(1, self.N - 1, o) for o in source.offset_calls],
                                 'offsets come from rng.randint(1, est - 1)')
                for offset in source.offset_calls:
                    self.assertTrue(1 <= offset <= self.N - 1, offset)
                self.assertGreater(len(set(source.page_calls)), 1)
                keys = [r['k'] for r in got]
                self.assertEqual(len(keys), len(set(keys)), 'rows are deduplicated')
                self.assertGreater(len(keys), per)
                self.assertLessEqual(len(keys), verify.SOURCE_ROWS)

    def test_windows_start_at_the_keys_the_offsets_name(self):
        source = self.text_source()
        got = self.check(source, Recording(forced=[300, 600])).source_sample()
        self.assertEqual(source.page_calls, ['k0000', 'k0300', 'k0600'])
        self.assertEqual(len(got), 150)

    def test_overlapping_windows_are_deduplicated(self):
        source = self.text_source()
        got = self.check(source, Recording(forced=[10, 20])).source_sample()
        keys = [r['k'] for r in got]
        self.assertEqual(sorted(keys), ['k%04d' % i for i in range(70)])
        self.assertEqual(len(keys), len(set(keys)))

    def test_one_window_without_an_estimate_or_offset_lookup(self):
        class NoOffset(BareSource):
            def estimate_rows(self, table):
                return 1000

        class NoEstimate(BareSource):
            def key_at_offset(self, table, pk, lo, offset):
                raise AssertionError('not called without an estimate')

        class EstimateNone(SqlSource):
            def estimate_rows(self, table):
                return None

        class EstimateOne(SqlSource):
            def estimate_rows(self, table):
                return 1

        for cls in (BareSource, NoOffset, NoEstimate, EstimateNone, EstimateOne):
            with self.subTest(cls.__name__):
                source = self.text_source(cls)
                got = self.check(source, Recording(3)).source_sample()
                self.assertEqual(source.page_calls, ['k0000'])
                self.assertEqual(len(got), verify.SOURCE_ROWS // verify.WINDOWS)

    def test_an_offset_lookup_that_fails_or_finds_nothing_is_skipped(self):
        class Raising(SqlSource):
            def key_at_offset(self, table, pk, lo, offset):
                self.offset_calls.append(offset)
                if offset == 300:
                    raise RuntimeError('timeout')
                return SqlSource.key_at_offset(self, table, pk, lo, offset)

        source = self.text_source(Raising)
        got = self.check(source, Recording(forced=[300, 600])).source_sample()
        self.assertEqual(source.page_calls, ['k0000', 'k0600'])
        self.assertEqual(len(got), 100)
        source = self.text_source()
        got = self.check(source, Recording(forced=[5000, 600])).source_sample()   # past the end: None
        self.assertEqual(source.page_calls, ['k0000', 'k0600'])

    def test_integer_keys_do_not_use_offsets(self):
        source = SqlSource('mysql').add('t', [col('mysql', 'int', scale=0), value_column('mysql')], ['k'],
                                        typed_rows('mysql', list(range(1, 2001))))
        rng = Recording(3)
        got = self.check(source, rng).source_sample()
        self.assertEqual(source.offset_calls, [])
        self.assertEqual([c[:2] for c in rng.calls], [(1, 2000)] * verify.WINDOWS)
        self.assertLessEqual(len(got), verify.SOURCE_ROWS)


if __name__ == '__main__':
    unittest.main()


class OffsetCapTest(unittest.TestCase):
    """The window offset is capped: the database walks that many index
    entries to find the start, on every verify run."""
    def test_a_huge_table_is_sampled_within_the_cap(self):
        offsets = []

        class Huge(object):
            def estimate_rows(self, table):
                return 500000000
            def key_at_offset(self, table, pk, lo, offset):
                offsets.append(offset)
                return 'k%09d' % offset
        check = verify.TableCheck(Huge(), None, 'mysql', 't', 't', 'p:t:', None)
        check.pk, check.rng = 'id', random.Random(7)
        with mock.patch.object(verify, 'MAX_OFFSET', 1000):
            starts = check._offset_starts('k000000000')
        self.assertEqual(len(starts), verify.WINDOWS)
        self.assertTrue(offsets and all(1 <= o <= 1000 for o in offsets), offsets)
