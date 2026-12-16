"""Oracle values written as CDC writes them (review OR-3, M9)."""
import datetime
import os
import sys
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import bulk_loader  # noqa: E402
import cdc_values  # noqa: E402


class _Cur(object):
    def __init__(self, rows):
        self.rows = rows

    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False

    def execute(self, sql, params=()):
        pass

    def fetchall(self):
        return self.rows


class _Conn(object):
    def __init__(self, rows):
        self.rows = rows

    def cursor(self, *a):
        return _Cur(self.rows)


ROWS = [('ID', 'NUMBER', 10, 0), ('TSTZ', 'TIMESTAMP(6) WITH TIME ZONE', None, 6),
        ('TSLTZ', 'TIMESTAMP(6) WITH LOCAL TIME ZONE', None, 6),
        ('IDS', 'INTERVAL DAY(2) TO SECOND(6)', 2, 6), ('IYM', 'INTERVAL YEAR(2) TO MONTH', 2, 0)]


def adapter():
    a = bulk_loader.OracleAdapter({})
    a.conn = _Conn(ROWS)
    return a


class OracleTypesTest(unittest.TestCase):
    def encoder(self):
        return cdc_values.row_encoder('oracle', adapter().column_types('APP.T'))

    def test_local_time_zone_has_the_fixed_width(self):
        enc = self.encoder()
        self.assertEqual(enc({'TSLTZ': datetime.datetime(2024, 3, 5, 6, 7, 8, 120000)})['TSLTZ'],
                         '2024-03-05T06:07:08.120000Z')
        self.assertEqual(enc({'TSLTZ': datetime.datetime(2024, 3, 5, 6, 7, 8)})['TSLTZ'],
                         '2024-03-05T06:07:08.000000Z')

    def test_time_zone_is_read_as_text_with_its_offset(self):
        a = adapter()
        a.column_types('APP.T')
        self.assertEqual(a._sql(a.VALUE_SQL, 'APP.T', 'ID'), (
            "SELECT ID, TO_CHAR(TSTZ, 'YYYY-MM-DD HH24:MI:SS.FF9 TZH:TZM') AS TSTZ, TSLTZ, IDS, IYM "
            "FROM APP.T WHERE ID = :1"))
        enc = self.encoder()
        self.assertEqual(enc({'TSTZ': '2024-03-05 11:37:08.120000000 +05:30'})['TSTZ'],
                         '2024-03-05T11:37:08.120000+05:30')
        self.assertEqual(enc({'TSTZ': '2024-03-05 06:07:08.000000000 +00:00'})['TSTZ'],
                         '2024-03-05T06:07:08.000000Z')

    def test_intervals_are_micro_durations(self):
        enc = self.encoder()
        ds = datetime.timedelta(days=1, hours=2, minutes=3, seconds=4, microseconds=500000)
        self.assertEqual(enc({'IDS': ds})['IDS'], '93784500000')
        self.assertEqual(enc({'IDS': -ds})['IDS'], '-93784500000')

        class YM(object):
            years, months = 1, 2
        # (14 months * 30.4375 days) in microseconds, as a Java double cast to long.
        self.assertEqual(enc({'IYM': YM()})['IYM'], str(int(14 * (365.25 / 12) * 86400 * 1e6)))


if __name__ == '__main__':
    unittest.main()
