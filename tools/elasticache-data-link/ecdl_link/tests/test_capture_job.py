"""A stopped SQL Server CDC capture job is found (ECDL 0.2.42).

On SQL Server the Agent job cdc.<database>_capture copies changes from the log
into the change tables Debezium reads. Stopped or disabled, Debezium keeps
polling and writing heartbeats, a deploy reports capture verified, and nothing
reaches the cache; sys.dm_cdc_errors stays empty. Three layers find it:

- the deploy preflight reads the job from msdb and blocks (or warns);
- the verify task reads it every VerifyIntervalMinutes, logs an ERROR verify:
  line and capture_job_running, which a metric filter turns into
  SourceCaptureJobRunning. Alerting on either is each company's own; ECDL
  creates no alarm for it.

These tests run the preflight end to end over the fake pymssql driver, check
the template's metric filter (and that no alarm or policy change came with
it), cross-check the metric filter and its Link dimension against what
verify.py emits, and check the docs say so.
"""
import ast
import contextlib
import io
import json
import os
import re
import sys
import unittest
from unittest import mock

ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
sys.path.insert(0, ROOT)
LOADER_DIR = os.path.join(ROOT, 'data-plane', 'bulk-loader')

from ecdl_link.preflight import BLOCK, WARN, Finding, preflight, sqlserver_capture_findings  # noqa: E402
from ecdl_link.provision import progress_key_base  # noqa: E402
from ecdl_link.safe_yaml import load_cfn  # noqa: E402
from ecdl_link import tables as tables_mod  # noqa: E402
from ecdl_link.tables import list_tables  # noqa: E402
from ecdl_link.tests.test_alarm_rules import _ops_anchors  # noqa: E402
from ecdl_link.tests.test_sqlserver_oracle_preflight import (  # noqa: E402
    MS_SOURCE, ms_doc, ms_responder)
from ecdl_link.tests.test_tables import (  # noqa: E402
    PASSWORD, PG_CLUSTER, SECRET_ARN, SOURCE_ARN, Clients, FakeDriver, FakeRds, FakeSecrets,
    mysql_responder, pg_responder)

LOADER = os.path.join(ROOT, 'infra', 'ecdl-loader-ecs.yaml')
VERIFY_PY = os.path.join(LOADER_DIR, 'verify.py')
JOB = 'cdc.inventory_capture'
PATH = 'source.prerequisites'

# The spec's shared SQL. Both copies must be this, after whitespace is folded.
SPEC_SQL = """
SELECT j.name, j.enabled, c.continuous,
       CASE WHEN a.start_execution_date IS NOT NULL AND a.stop_execution_date IS NULL
            THEN 1 ELSE 0 END AS running
FROM msdb.dbo.cdc_jobs c
JOIN msdb.dbo.sysjobs j ON j.job_id = c.job_id
LEFT JOIN msdb.dbo.sysjobactivity a ON a.job_id = c.job_id
 AND a.session_id = (SELECT MAX(session_id) FROM msdb.dbo.syssessions)
WHERE c.database_id = DB_ID() AND c.job_type = N'capture'
"""

START = "EXEC sys.sp_cdc_start_job @job_type = N'capture'"
ADD = "EXEC sys.sp_cdc_add_job @job_type = N'capture'"
CONTINUOUS = "EXEC sys.sp_cdc_change_job @job_type = N'capture', @continuous = 1"
ENABLE = "EXEC msdb.dbo.sp_update_job @job_name = N'{}', @enabled = 1".format(JOB)
GRANT = 'SELECT on msdb.dbo.cdc_jobs, msdb.dbo.sysjobs and msdb.dbo.sysjobactivity'
UNREADABLE = 'could not check whether the change data capture job is running'


def norm(sql):
    return ' '.join(sql.split())


def _clients():
    return Clients(secretsmanager=FakeSecrets('{"username": "sa", "password": "%s"}' % PASSWORD))


def run_preflight(doc=None, **kw):
    driver = FakeDriver(ms_responder(**kw))
    out = preflight(doc or ms_doc(), clients=_clients(), driver=driver)
    return out, driver


def ms_catalogue(**kw):
    return list_tables(None, SECRET_ARN, database='inventory', schema='dbo', clients=_clients(),
                       driver=FakeDriver(ms_responder(**kw)), source_cfg=MS_SOURCE)


def job_findings(summary):
    """The findings about the capture job (not the Agent or database checks)."""
    words = ('capture job', 'change data capture job', JOB)
    return [f for f in summary['findings']
            if f['path'] == PATH and any(w in f['message'] for w in words)
            and 'SQL Server Agent is running' not in f['message']]


# ── 1. the preflight, end to end ───────────────────────────────────────────
class PreflightCaptureJobTest(unittest.TestCase):
    def test_a_running_continuous_job_passes(self):
        out, _ = run_preflight()
        self.assertTrue(out['checked'], out)
        self.assertEqual(out['blocks'], 0, out)
        self.assertEqual(job_findings(out), [], out)

    def test_a_stopped_job_is_a_block(self):
        out, _ = run_preflight(job=[(JOB, 1, 1, 0)])
        self.assertEqual(out['blocks'], 1, out)
        found = [f for f in out['findings'] if f['level'] == BLOCK]
        self.assertEqual(len(found), 1, out)
        f = found[0]
        self.assertEqual(f['path'], PATH)
        self.assertIn('is not running', f['message'])
        self.assertIn(JOB, f['message'])
        self.assertIn(START, f['message'])
        self.assertIn('no change reaches the change tables and Debezium reports no error',
                      f['message'])

    def test_a_stopped_job_with_bit_values_as_booleans(self):
        # pymssql returns bit columns as bool; the CASE column is an int.
        out, _ = run_preflight(job=[(JOB, True, True, 0)])
        self.assertEqual(out['blocks'], 1, out)
        self.assertTrue(any('is not running' in f['message'] for f in job_findings(out)), out)

    def test_a_disabled_job_is_a_block_with_both_fixes(self):
        out, _ = run_preflight(job=[(JOB, 0, 1, 0)])
        self.assertEqual(out['blocks'], 1, out)
        f = [f for f in out['findings'] if f['level'] == BLOCK][0]
        self.assertEqual(f['path'], PATH)
        self.assertIn('is disabled', f['message'])
        self.assertIn(JOB, f['message'])
        self.assertIn(ENABLE, f['message'])
        self.assertIn(START, f['message'])
        # The enable comes first: starting a disabled job does nothing.
        self.assertLess(f['message'].index(ENABLE), f['message'].index(START))

    def test_no_job_is_a_block(self):
        out, _ = run_preflight(job=[])
        self.assertEqual(out['blocks'], 1, out)
        f = [f for f in out['findings'] if f['level'] == BLOCK][0]
        self.assertEqual(f['path'], PATH)
        self.assertIn('has no change data capture job', f['message'])
        self.assertIn(ADD, f['message'])

    def test_a_scheduled_job_is_a_warning(self):
        out, _ = run_preflight(job=[(JOB, 1, 0, 0)])
        self.assertEqual(out['blocks'], 0, out)
        warns = [f for f in out['findings'] if f['level'] == WARN and 'runs on a schedule' in f['message']]
        self.assertEqual(len(warns), 1, out)
        self.assertEqual(warns[0]['path'], PATH)
        self.assertIn(CONTINUOUS, warns[0]['message'])

    def test_unreadable_msdb_is_a_warning_naming_the_grant(self):
        out, _ = run_preflight(job='raise')
        self.assertTrue(out['checked'], out)
        self.assertEqual(out['blocks'], 0, out)
        warns = [f for f in out['findings'] if f['level'] == WARN and UNREADABLE in f['message']]
        self.assertEqual(len(warns), 1, out)
        self.assertEqual(warns[0]['path'], PATH)
        self.assertIn(GRANT, warns[0]['message'])
        self.assertNotIn(PASSWORD, repr(out))

    def test_a_one_time_load_is_not_checked(self):
        for job in ([(JOB, 1, 1, 0)], [(JOB, 0, 1, 0)], [], 'raise', [(JOB, 1, 0, 0)]):
            out, _ = run_preflight(ms_doc(mode='initial_load'), job=job)
            self.assertEqual(out['blocks'], 0, (job, out))
            self.assertEqual(job_findings(out), [], (job, out))

    def test_a_cdc_only_link_is_checked(self):
        out, _ = run_preflight(ms_doc(mode='cdc'), job=[(JOB, 1, 1, 0)])
        self.assertTrue(any(f['level'] == BLOCK and 'is not running' in f['message']
                            for f in out['findings']), out)

    def test_a_stopped_agent_is_reported_once(self):
        out, _ = run_preflight(agent='Stopped', job=[(JOB, 1, 1, 0)])
        blocks = [f for f in out['findings'] if f['level'] == BLOCK]
        self.assertEqual(len(blocks), 1, out)
        self.assertIn('SQL Server Agent is running', blocks[0]['message'])
        self.assertFalse(any('is not running' in f['message'] for f in out['findings']), out)

    def test_database_capture_off_is_reported_once(self):
        out, _ = run_preflight(cdc_db=0, job=[])
        self.assertEqual(out['blocks'], 1, out)
        self.assertIn('change data capture is enabled on the database',
                      [f for f in out['findings'] if f['level'] == BLOCK][0]['message'])
        self.assertFalse(any('has no change data capture job' in f['message']
                             for f in out['findings']), out)

    def test_an_unreadable_agent_status_still_checks_the_job(self):
        # No VIEW SERVER STATE: the Agent check is not a failure, so the job is checked.
        out, _ = run_preflight(agent=None, job=[(JOB, 1, 1, 0)])
        self.assertEqual(out['blocks'], 1, out)
        self.assertTrue(any('is not running' in f['message'] for f in out['findings']), out)

    def test_the_query_reads_only_this_databases_job_in_the_current_agent_session(self):
        _, driver = run_preflight()
        sent = [q for q, _params in driver.connection.queries if 'msdb.dbo.cdc_jobs' in q]
        self.assertEqual(len(sent), 1, driver.connection.queries)
        for part in ('MAX(session_id)', 'msdb.dbo.syssessions', 'DB_ID()', "job_type = N'capture'"):
            self.assertIn(part, sent[0])
        self.assertEqual(sent[0], norm(SPEC_SQL))

    def test_other_engines_are_unchanged(self):
        # MySQL and PostgreSQL catalogues never carry capture_job, and the
        # finding only looks at sqlserver.
        for engine in ('mysql', 'postgresql', 'oracle'):
            cat = {'engine': engine, 'listed': True, 'namespace': 'x', 'tables': [],
                   'prerequisites': [],
                   'capture_job': {'readable': True, 'jobs': []}}
            self.assertEqual(sqlserver_capture_findings({'mode': 'cdc', 'tables': []}, cat), [], engine)


# ── the finding function, over a catalogue ─────────────────────────────────
class CaptureJobFindingsTest(unittest.TestCase):
    def test_findings_are_on_source_prerequisites(self):
        cat = ms_catalogue(job=[(JOB, 1, 1, 0)])
        found = [f for f in sqlserver_capture_findings(ms_doc(), cat) if 'is not running' in f.message]
        self.assertEqual(len(found), 1, cat)
        self.assertIsInstance(found[0], Finding)
        self.assertEqual((found[0].level, found[0].path), (BLOCK, PATH))

    def test_an_older_catalogue_without_capture_job_adds_nothing(self):
        cat = ms_catalogue()
        cat.pop('capture_job', None)
        self.assertEqual(sqlserver_capture_findings(ms_doc(), cat), [])
        # Even with the prerequisites of an older catalogue (no 'key').
        for check in cat['prerequisites']:
            check.pop('key', None)
        self.assertEqual(sqlserver_capture_findings(ms_doc(), cat), [])

    def test_each_job_state(self):
        base = ms_catalogue()
        self.assertEqual(sqlserver_capture_findings(ms_doc(), base), [])
        cases = (
            ({'readable': True, 'jobs': [{'name': JOB, 'enabled': True, 'continuous': True,
                                           'running': False}]}, BLOCK, 'is not running'),
            ({'readable': True, 'jobs': [{'name': JOB, 'enabled': False, 'continuous': True,
                                           'running': False}]}, BLOCK, 'is disabled'),
            ({'readable': True, 'jobs': []}, BLOCK, 'has no change data capture job'),
            ({'readable': True, 'jobs': [{'name': JOB, 'enabled': True, 'continuous': False,
                                           'running': False}]}, WARN, 'runs on a schedule'),
            ({'readable': False, 'error': 'RuntimeError'}, WARN, UNREADABLE),
        )
        for cj, level, says in cases:
            found = sqlserver_capture_findings(ms_doc(), dict(base, capture_job=cj))
            self.assertEqual(len(found), 1, (cj, found))
            self.assertEqual((found[0].level, found[0].path), (level, PATH), cj)
            self.assertIn(says, found[0].message, cj)

    def test_a_failed_database_or_agent_check_skips_the_job(self):
        base = ms_catalogue()
        stopped = {'readable': True, 'jobs': [{'name': JOB, 'enabled': True, 'continuous': True,
                                                'running': False}]}
        for key in ('cdc_database', 'agent'):
            prereqs = [dict(c) for c in base['prerequisites']]
            target = [c for c in prereqs if c.get('key') == key]
            if not target:                        # the Agent row is only there when readable
                prereqs.append({'name': key, 'key': key, 'ok': False, 'block': True})
            else:
                target[0].update(ok=False, block=True)
            cat = dict(base, prerequisites=prereqs, capture_job=stopped)
            self.assertEqual(sqlserver_capture_findings(ms_doc(), cat), [], key)
        # Unknown (ok None) is not a failure: the job is still checked.
        prereqs = [dict(c, ok=None) if c.get('key') == 'agent' else c for c in base['prerequisites']]
        found = sqlserver_capture_findings(ms_doc(), dict(base, prerequisites=prereqs, capture_job=stopped))
        self.assertEqual(len(found), 1)


# ── list_tables carries the job ────────────────────────────────────────────
class ListTablesCaptureJobTest(unittest.TestCase):
    def test_the_spec_sql_is_the_module_constant(self):
        self.assertEqual(norm(tables_mod.MS_CAPTURE_JOB_SQL), norm(SPEC_SQL))

    def test_a_sqlserver_catalogue_has_the_job_with_booleans(self):
        cat = ms_catalogue()
        self.assertTrue(cat['listed'], cat)
        self.assertEqual(cat['capture_job'], {'readable': True, 'jobs': [
            {'name': JOB, 'enabled': True, 'continuous': True, 'running': True}]})
        job = cat['capture_job']['jobs'][0]
        for field in ('enabled', 'continuous', 'running'):
            self.assertIs(type(job[field]), bool, field)
        cat = ms_catalogue(job=[(JOB, 0, 0, 0)])
        self.assertEqual(cat['capture_job']['jobs'],
                         [{'name': JOB, 'enabled': False, 'continuous': False, 'running': False}])
        self.assertEqual(ms_catalogue(job=[])['capture_job'], {'readable': True, 'jobs': []})

    def test_the_prerequisites_carry_keys(self):
        cat = ms_catalogue()
        keys = {c.get('key'): c for c in cat['prerequisites']}
        self.assertEqual(keys['cdc_database']['name'], 'change data capture is enabled on the database')
        self.assertEqual(keys['agent']['name'], 'SQL Server Agent is running')

    def test_unreadable_msdb_still_lists_the_catalogue_and_hides_the_password(self):
        cat = ms_catalogue(job='raise')
        self.assertTrue(cat['listed'], cat)
        self.assertEqual(len(cat['tables']), 3)
        self.assertIs(cat['capture_job']['readable'], False)
        self.assertIn('RuntimeError', str(cat['capture_job'].get('error')))
        self.assertNotIn('jobs', cat['capture_job'])
        self.assertNotIn(PASSWORD, repr(cat))

    def test_the_helper_never_raises(self):
        class Broken(object):
            def cursor(self):
                raise RuntimeError('connection reset, password %s' % PASSWORD)
        out = tables_mod._sqlserver_capture_job(Broken())
        self.assertIs(out['readable'], False)
        self.assertNotIn(PASSWORD, repr(out))

    def test_mysql_and_postgresql_catalogues_have_no_capture_job(self):
        cat = list_tables(SOURCE_ARN, SECRET_ARN, database='Inventory', clients=Clients(),
                          driver=FakeDriver(mysql_responder()))
        self.assertTrue(cat['listed'], cat)
        self.assertNotIn('capture_job', cat)
        driver = FakeDriver(pg_responder())
        cat = list_tables(SOURCE_ARN, SECRET_ARN, database='shop', clients=Clients(rds=FakeRds(PG_CLUSTER)),
                          driver=driver)
        self.assertTrue(cat['listed'], cat)
        self.assertNotIn('capture_job', cat)
        self.assertFalse(any('msdb' in q for q, _ in driver.connection.queries))


# ── 2. the verify task, read from the loader package ───────────────────────
def _verify_constant(name):
    """A module-level constant of verify.py, evaluated from its source text."""
    with open(VERIFY_PY) as handle:
        tree = ast.parse(handle.read())
    for node in tree.body:
        if isinstance(node, ast.Assign) and any(getattr(t, 'id', None) == name for t in node.targets):
            return eval(compile(ast.Expression(node.value), VERIFY_PY, 'eval'),  # nosec B307 - repo file
                        {'__builtins__': {}})
    raise AssertionError('{} not found in verify.py'.format(name))


def _import_verify():
    if LOADER_DIR not in sys.path:
        sys.path.insert(0, LOADER_DIR)
    import verify  # noqa: E402
    return verify


class MsSource(object):
    """A SQL Server adapter for verify.py that answers by SQL."""
    def __init__(self, job=None, age=120):
        self.job = [{'name': JOB, 'enabled': 1, 'continuous': 1, 'running': 1}] if job is None else job
        self.age = age
        self.conn = None

    def __call__(self, _cfg):
        return self

    def connect(self):
        pass

    def query_rows(self, sql, params):
        if 'msdb.dbo.cdc_jobs' in sql:
            return list(self.job)
        if 'fn_cdc_get_max_lsn' in sql:
            return [{'age': self.age}]
        return []


def _verify_main(verify, link_name, adapter):
    env = {'SOURCE_ENGINE': 'sqlserver', 'PROGRESS_KEY_BASE': progress_key_base(link_name),
           'SOURCE_TLS': 'false'}
    out = io.StringIO()
    with mock.patch.dict(os.environ, {'SOURCE_TLS': 'false'}), contextlib.redirect_stdout(out):
        verify.main(env=env, adapters={'sqlserver': adapter}, target=object(), sleep=lambda s: None)
    return [json.loads(line) for line in out.getvalue().splitlines() if line.startswith('{')]


class VerifySharedSqlTest(unittest.TestCase):
    def test_verify_runs_the_same_sql_as_the_preflight(self):
        verify_sql = _verify_constant('MSSQL_CAPTURE_JOB_SQL')
        self.assertEqual(norm(verify_sql), norm(tables_mod.MS_CAPTURE_JOB_SQL))
        self.assertEqual(norm(verify_sql), norm(SPEC_SQL))


# ── 3. the alarm on the loader stack ───────────────────────────────────────
def _loader():
    with open(LOADER) as handle:
        return load_cfn(handle)






def _services(statement):
    svc = (statement.get('Principal') or {}).get('Service')
    return svc if isinstance(svc, list) else [svc]




def _filter_matches(pattern, record):
    """CloudWatch Logs JSON filter for `{ $.a = "x" && $.b >= 0 }` patterns."""
    body = pattern.strip()
    assert body.startswith('{') and body.endswith('}'), pattern
    for clause in body[1:-1].split('&&'):
        m = re.match(r'\s*\$\.(\w+)\s*(=|>=)\s*(.+?)\s*$', clause)
        assert m, clause
        field, op, want = m.groups()
        if field not in record:
            return False
        got = record[field]
        if op == '=':
            if got != json.loads(want):
                return False
        elif not (isinstance(got, (int, float)) and got >= float(want)):
            return False
    return True


class CaptureJobTemplateTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.t = _loader()
        cls.res = cls.t['Resources']
        with open(LOADER) as handle:
            cls.text = handle.read()

    def test_resources_are_where_the_spec_puts_them(self):
        self.assertIn('  VerifyCaptureJobMetric:\n    Type: AWS::Logs::MetricFilter', self.text)
        names = list(self.res)
        self.assertEqual(abs(names.index('VerifyCaptureJobMetric') - names.index('VerifyCaptureAgeMetric')), 1)

    def test_the_metric_filter(self):
        r = self.res['VerifyCaptureJobMetric']
        self.assertEqual(r['Type'], 'AWS::Logs::MetricFilter')
        self.assertEqual(r['Condition'], 'Verify')
        p = r['Properties']
        self.assertEqual(p['LogGroupName'], {'Ref': 'LogGroup'})
        self.assertEqual(p['FilterPattern'], '{ $.ecdl_verify = "source" && $.capture_job_running >= 0 }')
        self.assertEqual(p['MetricTransformations'], [{
            'MetricNamespace': 'ECDL/Verify', 'MetricName': 'SourceCaptureJobRunning',
            'MetricValue': '$.capture_job_running', 'Dimensions': [{'Key': 'Link', 'Value': '$.link'}]}])

    def test_no_new_parameters(self):
        for name in self.t['Parameters']:
            self.assertNotIn('CaptureJob', name)

    def test_the_metric_dimension_is_the_link_name(self):
        # The Link dimension is the link's name, so a customer's own alarm can
        # select one link: verify.py reads it from PROGRESS_KEY_BASE.
        verify = _import_verify()
        for name in ('my-link', 'orders_v2', 'a.b-c'):
            self.assertEqual(progress_key_base(name).split(':')[1], name)
            records = _verify_main(verify, name, MsSource())
            source = [r for r in records if r.get('ecdl_verify') == 'source']
            self.assertEqual([r['link'] for r in source], [name], records)

    def test_ecdl_creates_no_alarm_for_it(self):
        # Alerting is each company's own: ECDL logs the error and publishes the
        # metric, and adds no alarm, topic statement or key statement for it.
        for name, r in self.res.items():
            self.assertNotEqual(r['Type'], 'AWS::CloudWatch::Alarm', name)
        self.assertNotIn('capture-job-stopped', self.text)
        for res, key in (('LoadAlarmTopicPolicy', 'PolicyDocument'), ('LogKey', 'KeyPolicy')):
            statements = self.res[res]['Properties'][key]['Statement']
            self.assertFalse([st for st in statements if 'cloudwatch.amazonaws.com' in _services(st)], res)

    def test_the_metric_filter_matches_what_verify_emits(self):
        pattern = self.res['VerifyCaptureJobMetric']['Properties']['FilterPattern']
        value = self.res['VerifyCaptureJobMetric']['Properties']['MetricTransformations'][0]['MetricValue']
        field = value[len('$.'):]
        verify = _import_verify()
        for job, want in (([{'name': JOB, 'enabled': 1, 'continuous': 1, 'running': 1}], 1),
                          ([{'name': JOB, 'enabled': 1, 'continuous': 1, 'running': 0}], 0),
                          ([{'name': JOB, 'enabled': 0, 'continuous': 1, 'running': 0}], 0),
                          ([], 0)):
            source = [r for r in _verify_main(verify, 'my-link', MsSource(job=job))
                      if r.get('ecdl_verify') == 'source']
            self.assertEqual(len(source), 1)
            self.assertTrue(_filter_matches(pattern, source[0]), source)
            self.assertEqual(source[0][field], want)

        class Unreadable(MsSource):
            def query_rows(self, sql, params):
                if 'msdb.dbo.cdc_jobs' in sql:
                    raise RuntimeError('The SELECT permission was denied')
                return MsSource.query_rows(self, sql, params)
        source = [r for r in _verify_main(verify, 'my-link', Unreadable())
                  if r.get('ecdl_verify') == 'source']
        # No datapoint: an unreadable job is not reported as stopped.
        self.assertFalse(_filter_matches(pattern, source[0]), source)
        # The other metric filters still see this record (no regression).
        age = self.res['VerifyCaptureAgeMetric']['Properties']['FilterPattern']
        self.assertTrue(_filter_matches(age, source[0]), source)


# ── 4. docs ────────────────────────────────────────────────────────────────
def _read(*parts):
    with open(os.path.join(ROOT, *parts)) as handle:
        return handle.read()


class CaptureJobDocsTest(unittest.TestCase):
    def test_operations_has_the_runbook_and_no_alarm_row(self):
        ops = _read('docs', 'operations.md')
        self.assertRegex(ops, r'(?m)^### SQL Server capture job stopped\s*$')
        self.assertIn('sql-server-capture-job-stopped', _ops_anchors())
        self.assertFalse([line for line in ops.splitlines()
                          if line.startswith('|') and '-capture-job-stopped' in line])
        section = ops[ops.index('### SQL Server capture job stopped'):]
        nxt = re.search(r'\n#{2,3} ', section[4:])
        section = ' '.join((section[:nxt.start() + 4] if nxt else section).split())
        for text in ('sp_cdc_help_jobs', 'sp_cdc_start_job', 'ERROR verify:', 'SourceCaptureJobRunning'):
            self.assertIn(text, section)

    def test_prerequisites_no_longer_say_the_preflight_cannot_connect(self):
        pre = ' '.join(_read('docs', 'prerequisites.md').split())
        self.assertNotIn('because it does not connect to SQL Server sources', pre)
        self.assertNotIn('capture-job-stopped', pre)
        self.assertIn('SourceCaptureJobRunning', pre)

    def test_readme_and_release_notes(self):
        readme = ' '.join(_read('README.md').split())
        self.assertIn('the CDC capture job stopped, disabled or missing', readme)
        notes = _read('RELEASE_NOTES.md')
        first = re.search(r'(?m)^## (\S+)', notes)
        # The release that ships the check is the newest section.
        self.assertEqual(first.group(1), _read('VERSION').strip())
        top = notes[first.start():notes.index('\n## ', first.end())]
        self.assertIn('capture job', top)


if __name__ == '__main__':
    unittest.main()
