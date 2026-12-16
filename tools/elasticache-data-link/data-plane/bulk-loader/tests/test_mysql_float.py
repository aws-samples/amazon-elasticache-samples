"""MySQL FLOAT (review MY-1, MY-3): the loader reads the stored 4-byte value."""
import os
import struct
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


def f32(x):
    return struct.unpack('<f', struct.pack('<f', x))[0]


class MySqlFloatTest(unittest.TestCase):
    def adapter(self):
        a = bulk_loader.MySQLAdapter({'database': 'shop'})
        a.conn = _Conn([('id', 'int', None, 0, 'int', 'NO'),
                        ('lat', 'float', None, None, 'float', 'YES'),
                        ('price', 'float', None, 2, 'float(10,2)', 'YES')])
        return a

    def test_float_columns_are_read_as_a_double(self):
        a = self.adapter()
        self.assertEqual(a._sql(a.PAGE_SQL, 'places', 'id'),
                         'SELECT `id`, (`lat` + 0e0) AS `lat`, (`price` + 0e0) AS `price` FROM '
                         '`places` WHERE `id` >= %s AND `id` <= %s ORDER BY `id` LIMIT %s')
        self.assertEqual(a._sql(a.OFFSET_SQL, 'places', 'id'),
                         'SELECT `id` AS k FROM `places` WHERE `id` >= %s ORDER BY `id` LIMIT 1 OFFSET %s')

    def test_written_as_cdc_writes_them(self):
        enc = cdc_values.row_encoder('mysql', self.adapter().column_types('places'))
        out = enc({'id': 1, 'lat': f32(47.606209), 'price': f32(12.34)})
        self.assertEqual(out, {'id': '1', 'lat': '47.60621', 'price': '12.34000015258789'})
        self.assertEqual(enc({'lat': f32(3.1415927)})['lat'], '3.1415927')
        self.assertEqual(enc({'lat': f32(123456789.0)})['lat'], '1.2345679E8')


if __name__ == '__main__':
    unittest.main()


class MySqlJsonAndSpatialTest(unittest.TestCase):
    """Review MY-4 (JSON doubles) and MY-6 (spatial types)."""
    def test_json_doubles_follow_the_binlog_formatter(self):
        self.assertEqual(cdc_values.json_text_compact('{"a": [1, 2.50, 1e20, 12345678.9], "s": "1e5"}'),
                         '{"a":[1,2.5,100000000000000000000,12345678.90000000037252902984619140625],'
                         '"s":"1e5"}')
        self.assertEqual(cdc_values.json_text_compact('[true, false, null, -0.5]'), '[true,false,null,-0.5]')

    def test_geometry_is_the_debezium_struct(self):
        wkb = bytes.fromhex('0101000000000000000000f03f0000000000000040')     # POINT(1 2)
        enc = cdc_values.row_encoder('mysql', [{'name': 'g', 'type': 'geometry'},
                                               {'name': 'p', 'type': 'point'}])
        out = enc({'g': bytes(4) + wkb, 'p': (4326).to_bytes(4, 'little') + wkb})
        self.assertEqual(out['g'], '{"srid":null,"wkb":"AQEAAAAAAAAAAADwPwAAAAAAAABA"}')
        self.assertEqual(out['p'], '{"srid":4326,"wkb":"AQEAAAAAAAAAAADwPwAAAAAAAABA","x":1.0,"y":2.0}')
