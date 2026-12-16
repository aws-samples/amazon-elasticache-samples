"""SQL Server sub-millisecond date/time values (review MS-1, MS-2).

pymssql returns microseconds and binds milliseconds, so datetime2(7), time(7) and
datetimeoffset(7) lost digits: a loaded key differed from CDC's and a chunk's
upper bound cut off its newest rows. These columns are now read as text."""
import os
import sys
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import bulk_loader  # noqa: E402
import cdc_values  # noqa: E402


class FakeCursor(object):
    def __init__(self, log, rows):
        self.log, self.rows = log, rows

    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False

    def execute(self, sql, params=()):
        self.log.append(' '.join(sql.split()))

    def fetchall(self):
        return list(self.rows)

    def fetchone(self):
        return self.rows[0] if self.rows else None


class FakeConn(object):
    def __init__(self, columns):
        self.log, self.columns = [], columns

    def cursor(self, as_dict=True):
        return FakeCursor(self.log, self.columns)


COLUMNS = [{'name': 'ts', 'type': 'datetime2', 'scale': 7},
           {'name': 'id', 'type': 'int', 'scale': 0},
           {'name': 'at', 'type': 'time', 'scale': 7},
           {'name': 'off', 'type': 'datetimeoffset', 'scale': 7},
           {'name': 'old', 'type': 'datetime2', 'scale': 3},
           {'name': 'legacy', 'type': 'datetime', 'scale': 3}]


def adapter():
    a = bulk_loader.SQLServerAdapter({})
    a.conn = FakeConn(COLUMNS)
    return a


class SqlTest(unittest.TestCase):
    def test_sub_millisecond_columns_are_selected_as_text(self):
        a = adapter()
        sql = a._sql(a.PAGE_SQL, 'dbo.events', 'ts')
        self.assertEqual(sql, (
            'SELECT TOP (%s) CAST([ts] AS varchar(40)) AS [ts], [id], '
            'CAST([at] AS varchar(40)) AS [at], CAST([off] AS varchar(40)) AS [off], '
            '[old], [legacy] FROM [dbo].[events] WHERE [ts] >= %s AND [ts] <= %s ORDER BY [ts]'))

    def test_bounds_and_key_reads_of_a_text_key_are_text(self):
        a = adapter()
        self.assertEqual(a._sql(a.BOUNDS_SQL, 'dbo.events', 'ts'),
                         'SELECT CAST(MIN([ts]) AS varchar(40)) AS lo, '
                         'CAST(MAX([ts]) AS varchar(40)) AS hi FROM [dbo].[events]')
        self.assertEqual(a._sql(a.LAST_SQL, 'dbo.events', 'ts'),
                         'SELECT TOP (1) CAST([ts] AS varchar(40)) AS k FROM [dbo].[events] '
                         'ORDER BY [ts] DESC')
        self.assertIn('SELECT CAST([ts] AS varchar(40)) AS k FROM',
                      a._sql(a.OFFSET_SQL, 'dbo.events', 'ts'))
        # An integer key keeps its native bounds; only the row columns change.
        self.assertEqual(a._sql(a.BOUNDS_SQL, 'dbo.events', 'id'),
                         'SELECT MIN([id]) AS lo, MAX([id]) AS hi FROM [dbo].[events]')

    def test_a_table_without_such_columns_is_read_as_before(self):
        a = bulk_loader.SQLServerAdapter({})
        a.conn = FakeConn([{'name': 'id', 'type': 'int', 'scale': 0},
                           {'name': 'old', 'type': 'datetime2', 'scale': 3}])
        self.assertEqual(a._sql(a.VALUE_SQL, 'dbo.t', 'id'), 'SELECT * FROM [dbo].[t] WHERE [id] = %s')


class FormatTest(unittest.TestCase):
    def enc(self):
        return cdc_values.row_encoder('sqlserver', adapter().column_types('dbo.events'))

    def test_seven_digits_reach_the_value_as_cdc_writes_it(self):
        out = self.enc()({'ts': '2024-03-05 06:07:08.1234567', 'id': 1,
                          'at': '23:59:59.9999999', 'off': '2024-03-05 11:37:08.1234560 +05:30'})
        self.assertEqual(out['ts'], '1709618828123456700')     # NanoTimestamp
        self.assertEqual(out['at'], '86399999999900')          # NanoTime
        self.assertEqual(out['off'], '2024-03-05T11:37:08.123456+05:30')

    def test_edges(self):
        enc = self.enc()
        out = enc({'ts': '1969-12-31 23:59:59.9999999', 'at': '00:00:00.0000000',
                   'off': '2024-03-05 06:07:08.0000000 +00:00'})
        self.assertEqual(out['ts'], '-100')
        self.assertEqual(out['at'], '0')
        self.assertEqual(out['off'], '2024-03-05T06:07:08Z')
        self.assertEqual(enc({'off': '2024-03-05 06:07:08.5000000 -08:00'})['off'],
                         '2024-03-05T06:07:08.5-08:00')

    def test_precision_four_to_six_is_micros(self):
        enc = cdc_values.row_encoder('sqlserver', [
            {'name': 'ts', 'type': 'datetime2', 'precision': 5, 'as_text': True}])
        self.assertEqual(enc({'ts': '2024-03-05 06:07:08.12345'})['ts'], '1709618828123450')

    def test_text_flag_follows_precision(self):
        flags = {c['name']: c['as_text'] for c in adapter().column_types('dbo.events')}
        self.assertEqual(flags, {'ts': True, 'id': False, 'at': True, 'off': True,
                                 'old': False, 'legacy': False})


class ConnectTest(unittest.TestCase):
    """A datetime parameter is bound with pymssql's default (milliseconds).
    use_datetime2 sends six fraction digits, which SQL Server refuses to
    convert to datetime or smalldatetime, so a table keyed by either could not
    be loaded or verified (seen live on SQL Server 2022)."""
    def test_no_use_datetime2(self):
        import types
        seen = {}
        fake = types.ModuleType('pymssql')
        fake.connect = lambda **kw: seen.update(kw) or object()
        saved = sys.modules.get('pymssql')
        sys.modules['pymssql'] = fake
        try:
            bulk_loader.SQLServerAdapter({'host': 'h', 'user': 'u', 'password': 'p',
                                          'database': 'd'}).connect()
        finally:
            if saved is None:
                sys.modules.pop('pymssql', None)
            else:
                sys.modules['pymssql'] = saved
        self.assertTrue(seen)
        self.assertNotIn('use_datetime2', seen)


if __name__ == '__main__':
    unittest.main()
