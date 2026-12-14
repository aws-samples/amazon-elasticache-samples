"""SQL Server and Oracle source checks before deploy (review MS-3..MS-5, OR-1, OR-4, OR-5).

The control plane reads these catalogues with pymssql and oracledb, like MySQL and
PostgreSQL, so a table that would load once and never update is refused before
any stack exists."""
import os
import sys
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))))

from ecdl_link.preflight import (  # noqa: E402
    BLOCK, keyless_findings, name_case_findings, oracle_capture_findings, preflight,
    prerequisite_warnings, sqlserver_capture_findings)
from ecdl_link.tables import list_tables  # noqa: E402
from ecdl_link.tests.test_tables import (  # noqa: E402
    PASSWORD, SECRET_ARN, Clients, FakeDriver, FakeRds, FakeSecrets)

MS_INSTANCE_ARN = 'arn:aws:rds:us-east-2:000000000001:db:inv'
JSON_FIELD = 'password'  # the field name inside the secret JSON
MS_SOURCE = {'kind': 'external', 'engine': 'sqlserver', 'host': '10.0.0.5', 'port': 1433,
             'database': 'inventory', 'schema': 'dbo', 'username': 'sa',
             'secret_json_key': JSON_FIELD, 'tls': False, 'secret_arn': SECRET_ARN}
TARGET = 'arn:aws:elasticache:us-east-2:000000000001:replicationgroup:cache'


RUNNING_JOB = [('cdc.inventory_capture', 1, 1, 1)]   # name, enabled, continuous, running


def ms_responder(tracked=None, signal=True, signal_tracked=True, cdc_db=1,
                 edition='Developer Edition (64-bit)', agent='Running', job=None):
    """`job`: the capture-job rows (name, enabled, continuous, running); None is
    one running continuous enabled job, [] no job, 'raise' an unreadable msdb."""
    tracked = {'orders': True, 'lines': True} if tracked is None else tracked
    job = RUNNING_JOB if job is None else job

    def respond(sql, params):
        # First: the capture-job query joins several catalogues of its own.
        if 'msdb.dbo.cdc_jobs' in sql:
            if job == 'raise':
                # A driver message carrying the password must not reach the result.
                raise RuntimeError('The SELECT permission was denied on msdb.dbo.cdc_jobs '
                                   '(login sa, password %s)' % PASSWORD)
            return list(job)
        if 'FROM sys.tables t' in sql and 'is_tracked_by_cdc' in sql:
            rows = [(name, 10, flag) for name, flag in tracked.items()]
            if signal:
                rows.append(('ecdl_signal_ms1', 0, signal_tracked))
            return rows
        if 'FROM sys.columns c' in sql:
            return [(t, 'id', 'int', False) for t in tracked] + [('orders', 'note', 'nvarchar', True)]
        if 'is_primary_key = 1' in sql:
            return [(t, 'id') for t in tracked]
        if 'FROM sys.schemas' in sql:
            return [('dbo',), ('sales',)]
        if 'is_cdc_enabled' in sql:
            return [(cdc_db,)]
        if "SERVERPROPERTY('Edition')" in sql:
            return [(edition,)]
        if 'dm_server_services' in sql:
            return [(agent,)] if agent else []
        return []
    return respond


def ms_doc(tables=('orders', 'lines'), mode='initial_load_and_cdc', **source):
    return {'name': 'ms1', 'mode': mode, 'source': dict(MS_SOURCE, **source),
            'target': {'arn': TARGET}, 'tables': list(tables)}


def ms_preflight(doc, **kw):
    clients = Clients(secretsmanager=FakeSecrets('{"username": "sa", "password": "%s"}' % PASSWORD))
    return preflight(doc, clients=clients, driver=FakeDriver(ms_responder(**kw)))


def messages(summary, level=BLOCK):
    return [f['message'] for f in summary['findings'] if f['level'] == level]


class SqlServerPreflightTest(unittest.TestCase):
    def test_an_external_source_is_read_and_a_good_link_passes(self):
        out = ms_preflight(ms_doc())
        self.assertTrue(out['checked'], out)
        self.assertEqual(out['blocks'], 0, out)

    def test_it_connects_the_way_the_loader_does(self):
        driver = FakeDriver(ms_responder())
        clients = Clients(secretsmanager=FakeSecrets('{"username": "sa", "password": "%s"}' % PASSWORD))
        result = list_tables(None, SECRET_ARN, database='inventory', schema='dbo', clients=clients,
                             driver=driver, source_cfg=MS_SOURCE)
        self.assertTrue(result['listed'], result)
        kw = driver.connect_kwargs
        self.assertEqual((kw['server'], kw['port'], kw['database'], kw['user']),
                         ('10.0.0.5', '1433', 'inventory', 'sa'))
        self.assertIsNone(kw['encryption'])          # the link says tls: false
        self.assertTrue(driver.connection.closed)
        self.assertNotIn(PASSWORD, repr(result))
        driver = FakeDriver(ms_responder())
        list_tables(None, SECRET_ARN, database='inventory', schema='dbo', clients=clients,
                    driver=driver, source_cfg=dict(MS_SOURCE, tls=True))
        self.assertEqual(driver.connect_kwargs['encryption'], 'require')

    def test_a_table_without_change_data_capture_is_blocked(self):
        out = ms_preflight(ms_doc(), tracked={'orders': True, 'lines': False})
        self.assertTrue(any("'lines' does not have change data capture" in m and
                            "@source_name = N'lines'" in m for m in messages(out)), out)
        # A one-time load does not need it.
        self.assertEqual(ms_preflight(ms_doc(mode='initial_load'),
                                      tracked={'orders': True, 'lines': False})['blocks'], 0)

    def test_the_signalling_table_must_exist_with_capture(self):
        out = ms_preflight(ms_doc(), signal=False)
        self.assertTrue(any('ecdl_signal_ms1' in m and 'does not exist' in m for m in messages(out)), out)
        out = ms_preflight(ms_doc(), signal_tracked=False)
        self.assertTrue(any('ecdl_signal_ms1' in m and 'change data capture' in m
                            for m in messages(out)), out)

    def test_database_capture_edition_and_agent_are_blocks(self):
        for kw, says in (({'cdc_db': 0}, 'change data capture is enabled on the database'),
                         ({'edition': 'Express Edition (64-bit)'}, 'edition supports'),
                         ({'agent': 'Stopped'}, 'SQL Server Agent is running')):
            out = ms_preflight(ms_doc(), **kw)
            self.assertTrue(any(says in m for m in messages(out)), (kw, out))
        # Agent status that cannot be read (no VIEW SERVER STATE) is not a block.
        self.assertEqual(ms_preflight(ms_doc(), agent=None)['blocks'], 0)

    def test_a_name_in_another_case_is_blocked(self):
        out = ms_preflight(ms_doc(tables=('Orders', 'lines')))
        self.assertTrue(any("'Orders' is spelled 'orders'" in m for m in messages(out)), out)
        out = ms_preflight(ms_doc(schema='DBO'))
        self.assertTrue(any("schema 'DBO' is spelled 'dbo'" in m for m in messages(out)), out)



ORA_SOURCE_ARN = 'arn:aws:rds:us-east-2:000000000001:db:ora'
ORA_INSTANCE = {
    'DBInstanceArn': ORA_SOURCE_ARN, 'DBInstanceIdentifier': 'ora', 'Engine': 'oracle-ee',
    'EngineVersion': '19.0.0.0', 'Endpoint': {'Address': 'ora.x.us-east-2.rds.amazonaws.com',
                                              'Port': 1521},
    'MasterUsername': 'admin', 'DBName': 'ORCL', 'DBInstanceStatus': 'available',
    'DBSubnetGroup': {'DBSubnetGroupName': 'g', 'VpcId': 'vpc-1', 'Subnets': []},
    'VpcSecurityGroups': [], 'BackupRetentionPeriod': 1,
}


class FakeOracleRds(FakeRds):
    def describe_db_instances(self, **kwargs):
        return {'DBInstances': [ORA_INSTANCE]}


def ora_responder(logged=('ORDERS',), keys=('ORDERS', 'LINES'), all_logged='NO',
                  minimal='YES', log_mode='ARCHIVELOG', cdb='NO', signal=True):
    def respond(sql, params):
        if 'FROM all_tables' in sql:
            rows = [('ORDERS', 10), ('LINES', 20), ('NOKEY', 5)]
            if signal:
                rows.append(('ECDL_SIGNAL_ORA1', 0))
            return rows
        if 'FROM all_tab_columns' in sql:
            return [('ORDERS', 'ID', 'NUMBER', 'N'), ('LINES', 'ID', 'NUMBER', 'N'),
                    ('NOKEY', 'ID', 'NUMBER', 'N')]
        if "constraint_type = 'P'" in sql:
            return [(t, 'ID') for t in keys]
        if 'FROM v$database' in sql:
            return [(log_mode, minimal, all_logged, cdb)]
        if 'all_log_groups' in sql:
            return [(t,) for t in logged]
        return []
    return respond


def ora_doc(tables=('orders',), mode='initial_load_and_cdc'):
    return {'name': 'ora1', 'mode': mode,
            'source': {'arn': ORA_SOURCE_ARN, 'database': 'ORCL', 'schema': 'APP',
                       'secret_arn': SECRET_ARN},
            'target': {'arn': TARGET}, 'tables': list(tables)}


def ora_preflight(doc, **kw):
    clients = Clients(rds=FakeOracleRds(),
                      secretsmanager=FakeSecrets('{"username": "app", "password": "%s"}' % PASSWORD))
    return preflight(doc, clients=clients, driver=FakeDriver(ora_responder(**kw)))


class OraclePreflightTest(unittest.TestCase):
    def test_a_good_link_passes_and_names_are_upper_case(self):
        out = ora_preflight(ora_doc())
        self.assertTrue(out['checked'], out)
        self.assertEqual(out['blocks'], 0, out)

    def test_it_connects_with_the_service_name(self):
        driver = FakeDriver(ora_responder())
        clients = Clients(rds=FakeOracleRds(),
                          secretsmanager=FakeSecrets('{"username": "app", "password": "%s"}' % PASSWORD))
        result = list_tables(ORA_SOURCE_ARN, SECRET_ARN, database='ORCL', schema='app',
                             clients=clients, driver=driver)
        self.assertTrue(result['listed'], result)
        self.assertEqual(result['namespace'], 'APP')
        kw = driver.connect_kwargs
        self.assertEqual((kw['host'], kw['port'], kw['service_name'], kw['user']),
                         ('ora.x.us-east-2.rds.amazonaws.com', 1521, 'ORCL', 'app'))

    def test_a_table_without_all_column_logging_is_blocked(self):
        out = ora_preflight(ora_doc(tables=('orders', 'lines')))
        self.assertTrue(any("'lines' has no all-column supplemental logging" in m and
                            'ADD SUPPLEMENTAL LOG DATA (ALL) COLUMNS' in m for m in messages(out)), out)
        # Database-wide all-column logging covers every table.
        self.assertEqual(ora_preflight(ora_doc(tables=('orders', 'lines')), all_logged='YES')['blocks'], 0)

    def test_a_table_without_a_primary_key_is_blocked_even_with_an_id_column(self):
        out = ora_preflight(ora_doc(tables=('nokey',)), logged=('NOKEY',))
        self.assertTrue(any("'nokey' has no primary key" in m for m in messages(out)), out)
        cat = {'engine': 'oracle', 'listed': True, 'namespace': 'APP',
               'tables': [{'table': 'NOKEY', 'primary_key': [], 'columns': [{'name': 'ID'}]}]}
        self.assertEqual(keyless_findings({'mode': 'cdc', 'tables': ['nokey']}, cat), [])

    def test_database_logging_and_cdb_are_blocks(self):
        for kw, says in (({'log_mode': 'NOARCHIVELOG'}, 'ARCHIVELOG mode'),
                         ({'minimal': 'NO'}, 'minimal supplemental logging'),
                         ({'cdb': 'YES'}, 'multitenant container')):
            out = ora_preflight(ora_doc(), **kw)
            self.assertTrue(any(says in m for m in messages(out)), (kw, out))

    def test_the_signalling_table_must_exist(self):
        out = ora_preflight(ora_doc(), signal=False)
        self.assertTrue(any('ECDL_SIGNAL_ORA1' in m and 'does not exist' in m for m in messages(out)), out)

    def test_a_one_time_load_skips_the_capture_checks(self):
        out = ora_preflight(ora_doc(tables=('lines', 'nokey'), mode='initial_load'))
        self.assertEqual(out['blocks'], 0, out)

    def test_unreadable_v_database_is_not_a_block(self):
        cat = {'engine': 'oracle', 'listed': True, 'prerequisites': [
            {'name': 'Oracle logging settings', 'ok': None, 'detail': 'could not read'}]}
        self.assertEqual(prerequisite_warnings(cat), [])
        self.assertEqual(oracle_capture_findings({'mode': 'cdc', 'tables': []}, dict(cat, tables=[])), [])
        self.assertEqual(sqlserver_capture_findings({'mode': 'cdc', 'tables': []},
                                                    dict(cat, engine='sqlserver', tables=[])), [])


if __name__ == '__main__':
    unittest.main()


class NameCaseOtherEnginesTest(unittest.TestCase):
    """Review MY-7: the same check for MySQL and PostgreSQL."""
    def test_mysql_and_postgresql_names_in_another_case_are_blocked(self):
        for engine, ns in (('mysql', 'shop'), ('postgresql', 'public')):
            cat = {'engine': engine, 'listed': True, 'namespace': ns, 'schemas': [ns],
                   'tables': [{'table': 'orders', 'primary_key': ['id'], 'columns': []}]}
            out = name_case_findings({'tables': ['Orders']}, cat)
            self.assertEqual([f.level for f in out], [BLOCK], engine)
            self.assertEqual(name_case_findings({'tables': ['orders']}, cat), [], engine)

    def test_oracle_is_not_checked(self):
        cat = {'engine': 'oracle', 'listed': True, 'namespace': 'APP',
               'tables': [{'table': 'ORDERS', 'primary_key': ['ID'], 'columns': []}]}
        self.assertEqual(name_case_findings({'tables': ['orders']}, cat), [])
