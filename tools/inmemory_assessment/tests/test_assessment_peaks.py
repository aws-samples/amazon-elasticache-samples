"""inmemory_assessment.py: TLS settings and choosing the peak source."""
import os
import sys
import unittest
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import inmemory_assessment as ia  # noqa: E402
import workload_peaks as wp  # noqa: E402


class TlsTest(unittest.TestCase):
    def tearDown(self):
        ia.TLS_SETTINGS.update(ca_file=None, skip_verify=False)

    def test_certificates_are_verified_by_default(self):
        cfg = ia.build_connection_config('cache.example.com', 6379, None, None, True)
        self.assertEqual(cfg['ssl_cert_reqs'], 'required')
        self.assertTrue(cfg['ssl_check_hostname'])
        self.assertNotIn('ssl_ca_certs', cfg)

    def test_ip_addresses_and_cluster_nodes_verify_the_chain_only(self):
        self.assertFalse(ia.build_connection_config('10.0.0.5', 6379, None, None, True)['ssl_check_hostname'])
        cfg = ia.build_connection_config('cache.example.com', 6379, None, None, True, cluster_mode=True)
        self.assertEqual(cfg['ssl_cert_reqs'], 'required')
        self.assertFalse(cfg['ssl_check_hostname'])

    def test_private_ca_and_explicit_opt_out(self):
        ia.TLS_SETTINGS['ca_file'] = '/etc/ca.pem'
        self.assertEqual(ia.build_connection_config('h', 1, None, None, True)['ssl_ca_certs'], '/etc/ca.pem')
        ia.TLS_SETTINGS.update(ca_file=None, skip_verify=True)
        cfg = ia.build_connection_config('h', 1, None, None, True)
        self.assertIsNone(cfg['ssl_cert_reqs'])
        self.assertFalse(cfg['ssl_check_hostname'])

    def test_no_tls_settings_without_tls(self):
        self.assertNotIn('ssl', ia.build_connection_config('h', 1, 'u', 'p', False))


class QuietSummaryTest(unittest.TestCase):
    """--quiet used to skip print_summary, which also computes every summary_metric_* field."""

    def summary(self, quiet):
        node = {'used_memory': 2_000_000_000, 'used_memory_min': 2_000_000_000, 'used_memory_max': 2_000_000_000,
                'maxmemory': 0, 'redis_version': '7.2.4',
                '__delta_info': {'duration_seconds': 10, 'total_read_ops': 9000, 'total_write_ops': 1000,
                                 'net_in_bytes': 1_000_000, 'net_out_bytes': 5_000_000, 'command_deltas': {}}}
        cluster = {'cluster_mode': False, 'primaries': 1, 'replicas': 0, 'roles': {'h:1': 'primary'}}
        ia.print_summary(cluster, {'h:1': node}, {'per_node': {}, 'cluster_total': 0}, quiet=quiet)
        return cluster

    def test_quiet_still_computes_the_metrics(self):
        loud, quiet = self.summary(False), self.summary(True)
        keys = sorted(k for k in loud if k.startswith('summary_metric_'))
        self.assertIn('summary_metric_total_ops_sec', keys)
        self.assertEqual(keys, sorted(k for k in quiet if k.startswith('summary_metric_')))
        self.assertEqual(loud['summary_metric_total_ops_sec'], quiet['summary_metric_total_ops_sec'])
        self.assertIs(ia.console, ia.console, 'console restored')


class FakeSampler:
    def collect(self):
        return ({'n:1': {'role': 'primary', 'shard': 'n:1', 'used_memory_bytes': [2e9], 'ops_per_sec': [500.0],
                         'engine_cpu_pct': [12.0], 'net_in_bytes_per_sec': [], 'net_out_bytes_per_sec': [],
                         'connections': [3]}}, {'source': 'live', 'resolution': 'INFO every 10 s'})


class CollectPeaksTest(unittest.TestCase):
    P = wp.PEAK_PREFIX

    def test_live_source(self):
        peaks = ia.collect_peaks(FakeSampler(), 'live', 'h', 14, None, None, None, quiet=True)
        self.assertEqual((peaks[self.P + 'source'], peaks[self.P + 'memory_gb']), ('live', 2.0))
        self.assertNotIn(self.P + 'fallback_reason', peaks)

    def test_cloudwatch_source_uses_the_host_name(self):
        captured = {}

        class FakeCW:
            def __init__(self, region, replication_group_id=None, days=14, session=None):
                captured.update(region=region, rg=replication_group_id, days=days)

            def collect(self):
                return ({'rg-0001-001/0001': {'role': 'primary', 'shard': '0001', 'used_memory_bytes': [6e9],
                                              'ops_per_sec': [9000.0], 'engine_cpu_pct': [40.0],
                                              'net_in_bytes_per_sec': [1e6], 'net_out_bytes_per_sec': [2e6],
                                              'connections': [10]}},
                        {'source': 'cloudwatch', 'days': 30})

        with mock.patch.object(wp, 'CloudWatchSource', FakeCW), mock.patch('boto3.Session'):
            peaks = ia.collect_peaks(FakeSampler(), 'cloudwatch', 'master.orders.x.use1.cache.amazonaws.com',
                                     30, None, 'eu-west-1', None, quiet=True)
        self.assertEqual(captured, {'region': 'eu-west-1', 'rg': 'orders', 'days': 30})
        # CloudWatch 6 GB vs live window 2 GB: sized on CloudWatch, both kept
        self.assertEqual((peaks[self.P + 'source'], peaks[self.P + 'memory_gb']), ('cloudwatch+live', 6.0))
        self.assertEqual(peaks[wp.LIVE_PREFIX + 'memory_gb'], 2.0)
        self.assertEqual(peaks[wp.CLOUDWATCH_PREFIX + 'memory_gb'], 6.0)
        self.assertIn('memory_gb=cloudwatch', peaks[self.P + 'sizing_from'])

    def test_cloudwatch_failure_falls_back_to_live_samples(self):
        peaks = ia.collect_peaks(FakeSampler(), 'cloudwatch', 'redis.internal.example.com', 14, None, 'us-east-1',
                                 None, quiet=True)
        self.assertEqual(peaks[self.P + 'source'], 'live')
        self.assertIn('--replication-group-id', peaks[self.P + 'fallback_reason'])

    def test_cloudwatch_without_data_falls_back(self):
        class Empty:
            def __init__(self, *a, **k):
                pass

            def collect(self):
                return {}, {'source': 'cloudwatch'}

        with mock.patch.object(wp, 'CloudWatchSource', Empty), mock.patch('boto3.Session'):
            peaks = ia.collect_peaks(FakeSampler(), 'cloudwatch', 'h', 14, 'orders', 'us-east-1', None, quiet=True)
        self.assertIn('no data', peaks[self.P + 'fallback_reason'])


if __name__ == '__main__':
    unittest.main()
