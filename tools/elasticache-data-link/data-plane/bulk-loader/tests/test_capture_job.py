"""verify.py: the SQL Server CDC capture job (ECDL 0.2.42).

Stopped or disabled, the job copies nothing into the change tables, while
Debezium keeps polling and writing heartbeats and sys.dm_cdc_errors stays
empty. The verify task reads the job every VerifyIntervalMinutes and logs
capture_job_running (the loader stack's metric filter and
customer alerting can watch it), and prints an ERROR verify: line.

source_health first, over an adapter that answers the job and the capture-age
queries separately (either can fail), then whole main() runs.
"""
import contextlib
import io
import json
import os
import sys
import unittest
from unittest import mock

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.dirname(HERE))
import verify  # noqa: E402

JOB = 'cdc.shop_capture'
START = "EXEC sys.sp_cdc_start_job @job_type = N'capture'"
ADD = "EXEC sys.sp_cdc_add_job @job_type = N'capture'"


def job(enabled=1, continuous=1, running=1, name=JOB):
    return {'name': name, 'enabled': enabled, 'continuous': continuous, 'running': running}


class MsSource(object):
    """A SQL Server adapter: the job query and the capture-age query answered
    separately. `jobs`/`age` are the answers; `job_error`/`age_error` make that
    query raise. Also a factory for main(): calling it returns itself."""
    def __init__(self, jobs=None, age=120, job_error=False, age_error=False):
        self.jobs = [job()] if jobs is None else jobs
        self.age, self.job_error, self.age_error = age, job_error, age_error
        self.queries = []
        self.conn = None
        self.connected = False

    def __call__(self, _cfg):
        return self

    def connect(self):
        self.connected = True

    def query_rows(self, sql, params):
        self.queries.append((sql, params))
        if 'msdb.dbo.cdc_jobs' in sql:
            if self.job_error:
                raise RuntimeError('The SELECT permission was denied on the object cdc_jobs')
            return [dict(r) for r in self.jobs]
        if 'fn_cdc_get_max_lsn' in sql:
            if self.age_error:
                raise RuntimeError('Invalid object name sys.fn_cdc_get_max_lsn')
            return [{'age': self.age}]
        raise AssertionError('unexpected query: ' + sql)


def health(**kw):
    return verify.source_health(MsSource(**kw), 'sqlserver', {})


class SourceHealthCaptureJobTest(unittest.TestCase):
    def test_a_running_job_is_reported_and_is_no_problem(self):
        src = MsSource()
        rec, problem = verify.source_health(src, 'sqlserver', {})
        self.assertIsNone(problem)
        self.assertEqual(rec['capture_job_running'], 1)
        self.assertEqual(rec['capture_age_seconds'], 120)
        self.assertNotIn('capture_job_unreadable', rec)
        self.assertNotEqual(rec.get('capture_job_continuous'), 0)
        # The job first, with no parameters, then the capture age as before.
        self.assertEqual(src.queries[0], (verify.MSSQL_CAPTURE_JOB_SQL, ()))
        self.assertEqual(src.queries[1][0], verify.MSSQL_CAPTURE_SQL)
        self.assertEqual(len(src.queries), 2)

    def test_bit_columns_as_booleans(self):
        rec, problem = health(jobs=[job(True, True, True)])
        self.assertEqual((rec['capture_job_running'], problem), (1, None))
        rec, problem = health(jobs=[job(True, True, False)])
        self.assertEqual(rec['capture_job_running'], 0)
        self.assertIn('is not running', problem)

    def test_a_stopped_job_is_a_problem(self):
        rec, problem = health(jobs=[job(running=0)])
        self.assertEqual(rec['capture_job_running'], 0)
        self.assertEqual(rec['capture_age_seconds'], 120)
        self.assertIn(JOB, problem)
        self.assertIn('is not running', problem)
        self.assertIn(START, problem)

    def test_a_disabled_job_is_a_problem(self):
        rec, problem = health(jobs=[job(enabled=0, running=0)])
        self.assertEqual(rec['capture_job_running'], 0)
        self.assertIn(JOB, problem)
        self.assertIn('is disabled', problem)
        # Disabled wins even when the activity row still looks running.
        rec, problem = health(jobs=[job(enabled=0, running=1)])
        self.assertEqual(rec['capture_job_running'], 0)
        self.assertIn('is disabled', problem)

    def test_no_job_is_a_problem(self):
        rec, problem = health(jobs=[])
        self.assertEqual(rec['capture_job_running'], 0)
        self.assertIn('there is no change data capture job for this database', problem)
        self.assertIn(ADD, problem)

    def test_a_scheduled_job_between_runs_is_not_a_problem(self):
        rec, problem = health(jobs=[job(continuous=0, running=0)])
        self.assertEqual(rec['capture_job_running'], 1)
        self.assertEqual(rec['capture_job_continuous'], 0)
        self.assertIsNone(problem)

    def test_the_first_job_row_is_the_one_judged(self):
        rec, problem = health(jobs=[job(running=0), job(name='cdc.other_capture')])
        self.assertEqual(rec['capture_job_running'], 0)
        self.assertIn(JOB, problem)

    def test_an_unreadable_job_is_recorded_and_the_age_still_checked(self):
        rec, problem = health(job_error=True)
        self.assertEqual(rec['capture_job_unreadable'], 1)
        self.assertNotIn('capture_job_running', rec)
        self.assertEqual(rec['capture_age_seconds'], 120)
        self.assertIsNone(problem)
        rec, problem = health(job_error=True, age=3600)
        self.assertEqual(rec['capture_age_seconds'], 3600)
        self.assertIn('capture job is probably stopped', problem)

    def test_a_job_problem_wins_over_a_stale_age(self):
        rec, problem = health(jobs=[job(running=0)], age=3600)
        self.assertEqual((rec['capture_job_running'], rec['capture_age_seconds']), (0, 3600))
        self.assertIn('is not running', problem)
        rec, problem = health(jobs=[job(running=0)], age=None)
        self.assertIn('is not running', problem)

    def test_a_running_job_with_a_stale_age_is_the_age_problem(self):
        rec, problem = health(age=3600)
        self.assertEqual(rec['capture_job_running'], 1)
        self.assertIn('capture job is probably stopped', problem)
        self.assertIn('SQL Server Agent', health(age=None)[1])

    def test_an_unreadable_age_keeps_the_job_fields_and_problem(self):
        rec, problem = health(jobs=[job(running=0)], age_error=True)
        self.assertEqual(rec['capture_job_running'], 0)
        self.assertNotIn('capture_age_seconds', rec)
        self.assertIn('is not running', problem)
        rec, problem = health(jobs=[], age_error=True)
        self.assertEqual(rec['capture_job_running'], 0)
        self.assertIn(ADD, problem)

    def test_an_unreadable_age_with_no_job_problem_raises_as_before(self):
        with self.assertRaises(Exception):
            health(age_error=True)
        with self.assertRaises(Exception):
            health(jobs=[job(continuous=0, running=0)], age_error=True)
        with self.assertRaises(Exception):
            health(job_error=True, age_error=True)

    def test_other_engines_do_not_read_the_job(self):
        src = MsSource()
        self.assertEqual(verify.source_health(src, 'mysql', {}), (None, None))
        self.assertEqual(verify.source_health(src, 'oracle', {}), (None, None))
        self.assertEqual(src.queries, [])


class VerifyMainCaptureJobTest(unittest.TestCase):
    """main() over a SQL Server source: what lands in the log group."""
    LINK = 'ms-link'

    def run_main(self, src, tables=''):
        env = {'SOURCE_ENGINE': 'sqlserver', 'PROGRESS_KEY_BASE': 'ecdl:%s:bulkload' % self.LINK,
               'SOURCE_TLS': 'false', 'TABLES': tables}
        out = io.StringIO()
        with mock.patch.dict(os.environ, {'SOURCE_TLS': 'false'}), contextlib.redirect_stdout(out):
            code = verify.main(env=env, adapters={'sqlserver': src}, target=Unreachable(),
                               sleep=lambda s: None)
        self.assertEqual(code, 0)
        self.assertTrue(src.connected)
        lines = out.getvalue().splitlines()
        records = [json.loads(l) for l in lines if l.startswith('{')]
        errors = [l for l in lines if l.startswith('ERROR verify:')]
        return records, errors, out.getvalue()

    def source(self, records):
        found = [r for r in records if r.get('ecdl_verify') == 'source']
        self.assertEqual(len(found), 1, records)
        return found[0]

    def test_a_stopped_job_is_logged_as_a_metric_and_an_error(self):
        records, errors, out = self.run_main(MsSource(jobs=[job(running=0)]))
        src = self.source(records)
        self.assertEqual(src['link'], self.LINK)
        self.assertEqual(src['capture_job_running'], 0)
        self.assertEqual(src['capture_age_seconds'], 120)
        self.assertTrue(any('is not running' in e and JOB in e and START in e for e in errors), out)
        self.assertEqual(records[-1]['ecdl_verify'], 'run', out)

    def test_a_running_job_logs_no_error(self):
        records, errors, out = self.run_main(MsSource())
        src = self.source(records)
        self.assertEqual((src['link'], src['capture_job_running']), (self.LINK, 1))
        self.assertEqual(errors, [], out)

    def test_a_disabled_or_missing_job_is_an_error(self):
        for jobs, says in (([job(enabled=0, running=0)], 'is disabled'), ([], ADD)):
            records, errors, out = self.run_main(MsSource(jobs=jobs))
            self.assertEqual(self.source(records)['capture_job_running'], 0)
            self.assertTrue(any(says in e for e in errors), out)

    def test_an_unreadable_job_publishes_no_job_datapoint(self):
        records, errors, out = self.run_main(MsSource(job_error=True))
        src = self.source(records)
        self.assertEqual(src['capture_job_unreadable'], 1)
        self.assertNotIn('capture_job_running', src)
        self.assertEqual(errors, [], out)

    def test_an_unreadable_age_still_reports_a_stopped_job(self):
        records, errors, out = self.run_main(MsSource(jobs=[job(running=0)], age_error=True))
        src = self.source(records)
        self.assertEqual(src['capture_job_running'], 0)
        self.assertTrue(any('is not running' in e for e in errors), out)
        self.assertFalse(any('could not be read' in e for e in errors), out)

    def test_an_unreadable_age_with_a_running_job_is_could_not_be_read(self):
        records, errors, out = self.run_main(MsSource(age_error=True))
        self.assertEqual([r for r in records if r.get('ecdl_verify') == 'source'], [], out)
        self.assertTrue(any('could not be read' in e for e in errors), out)

    def test_the_tables_are_still_checked_after_a_job_problem(self):
        # The target here cannot be read, so the table is unchecked; what matters
        # is that the job problem did not end the run.
        records, errors, out = self.run_main(MsSource(jobs=[job(running=0)]), tables='orders')
        self.assertEqual(self.source(records)['capture_job_running'], 0)
        tables = [r for r in records if r.get('ecdl_verify') == 'table']
        self.assertEqual([t['table'] for t in tables], ['orders'], out)
        self.assertEqual(records[-1]['ecdl_verify'], 'run', out)


class Unreachable(object):
    """A cache target whose every command fails."""
    def __getattr__(self, name):
        def fail(*args, **kwargs):
            raise ConnectionError('target unreachable in this test')
        return fail


if __name__ == '__main__':
    unittest.main()
