"""Agent sizing tools, with the strands package stubbed out (no Bedrock needed)."""
import json
import os
import sys
import tempfile
import types
import unittest

HERE = os.path.dirname(os.path.abspath(__file__))
TOOL = os.path.dirname(HERE)
sys.path.insert(0, os.path.join(TOOL, 'agent'))

if 'strands' not in sys.modules:
    stub = types.ModuleType('strands')
    stub.Agent = object
    stub.tool = lambda fn: fn
    sys.modules['strands'] = stub

import elasticache_strands_agent as agent  # noqa: E402

# r8g-like catalog, the shape get_elasticache_instance_types returns
CATALOG = {
    'cache.r8g.xlarge': {'vcpu': 4, 'memory_gb': 31.6, 'network_gbps': 12.5},
    'cache.r8g.2xlarge': {'vcpu': 8, 'memory_gb': 63.2, 'network_gbps': 15},
    'cache.r8g.4xlarge': {'vcpu': 16, 'memory_gb': 126.4, 'network_gbps': 15},
    'cache.r8g.8xlarge': {'vcpu': 32, 'memory_gb': 252.9, 'network_gbps': 15},
    'cache.r7g.xlarge': {'vcpu': 4, 'memory_gb': 26.3, 'network_gbps': 12.5},
}


def calc(**kw):
    args = dict(memory_gb=10, ops_sec=50_000, bandwidth_gbps=0.5, instance_types_data=CATALOG)
    args.update(kw)
    return agent.calculate_shard_recommendation(**args)


class CpuTest(unittest.TestCase):
    def test_measured_engine_cpu_sets_shards_whatever_the_node_size(self):
        # 3 shards with the busiest main thread at 90%: 90 x 3 / 65 = 4.15 -> 5 shards.
        r = calc(engine_cpu_pct=90, current_shards=3)
        self.assertEqual(r['recommended_shards'], 5)
        self.assertEqual(r['limited_by'], 'cpu')
        self.assertAlmostEqual(r['limited_by_utilization_pct'], 83.1)
        self.assertEqual(r['cpu_basis'], 'measured engine CPU')
        for option in r['all_options']:
            self.assertEqual(option['shards_by_dimension']['cpu'], 5, option['instance_type'])
        self.assertAlmostEqual(r['engine_cpu_per_shard_pct'], 54.0)

    def test_more_vcpus_do_not_add_command_capacity(self):
        r = calc(ops_sec=900_000)
        caps = {o['instance_type']: o['estimated_rps_capacity'] for o in r['all_options']}
        self.assertEqual(caps['cache.r8g.xlarge'], caps['cache.r8g.8xlarge'])
        self.assertEqual(caps['cache.r8g.xlarge'], 200_000, '100K x 2 for enhanced I/O, not x vCPUs')
        # 900K / 200K = 4.5 -> 5 shards on every size
        self.assertTrue(all(o['shards'] == 5 for o in r['all_options']))
        self.assertEqual(r['cpu_basis'], 'ops/sec estimate (engine CPU not measured)')

    def test_complexity_lowers_the_estimate(self):
        r = calc(ops_sec=100_000, ecpu_complexity_factor=4.0)
        self.assertEqual(r['estimated_rps_capacity_per_shard'], 50_000)
        self.assertEqual(r['recommended_shards'], 2)

    def test_old_callers_without_cpu_arguments_still_work(self):
        r = agent.calculate_shard_recommendation(memory_gb=10, ops_sec=50_000, bandwidth_gbps=0.5)
        self.assertEqual(r['recommended_instance_type'], 'cache.r7g.xlarge')
        self.assertEqual(r['recommended_shards'], 1)


class MemoryAndNetworkTest(unittest.TestCase):
    def test_memory_against_usable_memory(self):
        # 50 GB: r8g.xlarge usable 23.7 GB -> 3 shards; r8g.2xlarge usable 47.4 -> 2; 4xlarge -> 1
        r = calc(memory_gb=50, ops_sec=1000)
        by_type = {o['instance_type']: o['shards'] for o in r['all_options']}
        self.assertEqual(by_type['cache.r8g.xlarge'], 3)
        self.assertEqual(by_type['cache.r8g.2xlarge'], 2)
        self.assertEqual(by_type['cache.r8g.4xlarge'], 1)
        self.assertEqual(r['recommended_instance_type'], 'cache.r8g.4xlarge')
        self.assertEqual(r['limited_by'], 'memory')

    def test_network_adds_shards_instead_of_failing(self):
        r = calc(memory_gb=5, ops_sec=1000, bandwidth_gbps=40)
        by_type = {o['instance_type']: o for o in r['all_options']}
        self.assertEqual(by_type['cache.r8g.xlarge']['shards'], 4)  # 40 / 12.5
        self.assertTrue(all(o['can_handle_bandwidth'] for o in r['all_options']))

    def test_newest_generation_per_size(self):
        r = calc()
        self.assertNotIn('cache.r7g.xlarge', [o['instance_type'] for o in r['all_options']])


def assessment(cluster, deltas=None):
    handle = tempfile.NamedTemporaryFile('w', suffix='.json', delete=False)
    json.dump({'cluster': cluster, 'keyspace': {'cluster_total': 10}, 'nodes': {}, 'deltas': deltas or {}}, handle)
    handle.close()
    return handle.name


class ParseTest(unittest.TestCase):
    BASE = {'summary_metric_memory_gb': 4.0, 'summary_metric_memory_max_gb': 4.2,
            'summary_metric_total_ops_sec': 1000.0, 'summary_metric_total_cluster_bandwidth_gbps': 0.1,
            'primaries': 2, 'replicas': 2, 'cluster_mode': True, 'engines_0': 'redis 7.2.4'}

    def test_cloudwatch_peaks_are_the_sizing_inputs(self):
        cluster = dict(self.BASE, summary_metric_peak_source='cloudwatch', summary_metric_peak_percentile='p99',
                       summary_metric_peak_window_days=14, summary_metric_peak_memory_gb=9.5,
                       summary_metric_peak_ops_sec=88_000.0, summary_metric_peak_network_gbps=3.2,
                       summary_metric_peak_engine_cpu_pct=72.0, summary_metric_peak_shards=4)
        path = assessment(cluster)
        self.addCleanup(os.unlink, path)
        r = agent.parse_migration_assessment(path)
        self.assertEqual(r['sizing_basis'], 'CloudWatch, 14 days, p99 of hourly peaks')
        self.assertEqual((r['memory_gb_for_sizing'], r['ops_sec_for_sizing'], r['bandwidth_gbps_for_sizing']),
                         (9.5, 88_000.0, 3.2))
        self.assertEqual((r['engine_cpu_pct_peak'], r['current_shards']), (72.0, 4), 'shards of the peak source')
        self.assertEqual(r['peaks']['source'], 'cloudwatch')

    def test_live_peaks_never_size_below_the_window_maximum(self):
        cluster = dict(self.BASE, summary_metric_peak_source='live', summary_metric_peak_percentile='p99',
                       summary_metric_peak_samples_per_node=30, summary_metric_peak_memory_gb=4.0,
                       summary_metric_peak_ops_sec=None, summary_metric_peak_network_gbps=None)
        path = assessment(cluster)
        self.addCleanup(os.unlink, path)
        r = agent.parse_migration_assessment(path)
        self.assertIn('live INFO samples', r['sizing_basis'])
        self.assertEqual(r['memory_gb_for_sizing'], 4.2)
        self.assertEqual(r['ops_sec_for_sizing'], 1000.0, 'falls back to the average when no peak')
        self.assertIsNone(r['engine_cpu_pct_peak'])

    def test_old_files_without_peaks_use_window_averages(self):
        r = agent.parse_migration_assessment(os.path.join(TOOL, 'examples', 'output.json'))
        self.assertIn('averages', r['sizing_basis'])
        self.assertIsNone(r['peaks'])
        self.assertEqual(r['ops_sec_for_sizing'], r['total_ops_sec'])
        self.assertEqual(r['memory_gb_for_sizing'], r['memory_gb'])

    def test_prompt_no_longer_sizes_per_vcpu(self):
        self.assertNotIn('~100K RPS per vCPU', agent.SYSTEM_PROMPT)
        self.assertNotIn('Instance vCPUs (~100K RPS per core', agent.SYSTEM_PROMPT)
        self.assertIn('engine_cpu_pct_peak', agent.SYSTEM_PROMPT)
        self.assertIn('sizing_basis', agent.SYSTEM_PROMPT)


if __name__ == '__main__':
    unittest.main()
