"""Agent sizing tools, with the strands package stubbed out (no Bedrock needed)."""
import json
import os
import sys
import tempfile
import types
import unittest
from unittest import mock

HERE = os.path.dirname(os.path.abspath(__file__))
TOOL = os.path.dirname(HERE)
sys.path.insert(0, os.path.join(TOOL, 'agent'))

if 'strands' not in sys.modules:
    stub = types.ModuleType('strands')
    stub.Agent = object
    stub.tool = lambda fn: fn
    sys.modules['strands'] = stub

import elasticache_strands_agent as agent  # noqa: E402

# The shape get_elasticache_instance_types returns, with Valkey On-Demand prices close to
# us-east-2 list prices so the cheapest-fit ranking is realistic.
def spec(vcpu, mem, gbps, hourly, burst=True, current=True):
    return {'vcpu': vcpu, 'memory_gb': mem, 'network_gbps': gbps, 'network_burst': burst,
            'hourly_usd': hourly, 'current_generation': current}


CATALOG = {
    'cache.t4g.micro': spec(2, 0.5, 5, 0.0128),
    'cache.t4g.small': spec(2, 1.37, 5, 0.0256),
    'cache.t4g.medium': spec(2, 3.09, 5, 0.052),
    'cache.m8g.large': spec(2, 7.12, 12.5, 0.1416),
    'cache.m8g.xlarge': spec(4, 14.18, 12.5, 0.2832),
    'cache.m7g.large': spec(2, 6.38, 12.5, 0.1264),
    'cache.r8g.large': spec(2, 15.81, 12.5, 0.1840),
    'cache.r8g.xlarge': spec(4, 31.6, 12.5, 0.3680),
    'cache.r8g.2xlarge': spec(8, 63.2, 15, 0.7360),
    'cache.r8g.4xlarge': spec(16, 126.4, 15, 1.4720),
    'cache.r8g.8xlarge': spec(32, 252.9, 15, 2.9440),
    'cache.r7g.xlarge': spec(4, 26.3, 12.5, 0.3496),
    'cache.c7gn.large': spec(2, 3.09, 25, 0.1632),
    'cache.c8gn.large': spec(2, 3.4, 25, 0.1700),
    'cache.r6gd.xlarge': spec(4, 26.3, 10, 0.6250),
    'cache.r5.large': spec(2, 13.07, 10, 0.1720, current=False),
    # Intel, still listed as current generation and a little cheaper per hour than m8g
    'cache.m5.large': spec(2, 6.38, 10, 0.1240),
    'cache.t3.small': spec(2, 1.37, 5, 0.0230),
}


def calc(**kw):
    args = dict(memory_gb=10, ops_sec=50_000, bandwidth_gbps=0.5, instance_types_data=CATALOG)
    args.update(kw)
    return agent.calculate_shard_recommendation(**args)


def by_type(result):
    return {o['instance_type']: o for o in result['all_options']}


class CpuTest(unittest.TestCase):
    def test_measured_engine_cpu_sets_shards_whatever_the_node_size(self):
        # 3 shards with the busiest main thread at 90%: 90 x 3 / 65 = 4.15 -> 5 shards on
        # every node with 4+ vCPUs, however many vCPUs it has.
        r = calc(engine_cpu_pct=90, current_shards=3)
        big = [o for o in r['all_options'] if o['vcpus'] >= 4]
        self.assertTrue(big)
        self.assertTrue(all(o['shards_by_dimension']['cpu'] == 5 for o in big))
        self.assertEqual(r['cpu_basis'], 'measured engine CPU')
        self.assertEqual(r['limited_by'], 'cpu')

    def test_nodes_without_io_threads_carry_less(self):
        # 2-vCPU nodes: 90 x 3 x 1.5 / 65 = 6.2 -> 7 shards
        r = calc(engine_cpu_pct=90, current_shards=3)
        self.assertEqual(by_type(r)['cache.m8g.large']['shards_by_dimension']['cpu'], 7)
        self.assertEqual(by_type(r)['cache.m8g.xlarge']['shards_by_dimension']['cpu'], 5)

    def test_more_vcpus_do_not_add_command_capacity(self):
        r = calc(ops_sec=900_000)
        opts = by_type(r)
        self.assertEqual(opts['cache.r8g.xlarge']['estimated_rps_capacity'], 200_000)
        self.assertEqual(opts['cache.r8g.8xlarge']['estimated_rps_capacity'], 200_000, 'not x vCPUs')
        self.assertEqual(opts['cache.m8g.large']['estimated_rps_capacity'], 100_000, 'no enhanced I/O')
        self.assertEqual(opts['cache.r8g.8xlarge']['shards'], 5)
        self.assertEqual(r['cpu_basis'], 'ops/sec estimate (engine CPU not measured)')

    def test_complexity_lowers_the_estimate(self):
        r = calc(ops_sec=100_000, ecpu_complexity_factor=4.0)
        self.assertEqual(by_type(r)['cache.r8g.xlarge']['estimated_rps_capacity'], 50_000)
        self.assertEqual(by_type(r)['cache.r8g.xlarge']['shards'], 2)

    def test_old_callers_without_cpu_arguments_still_work(self):
        r = agent.calculate_shard_recommendation(memory_gb=10, ops_sec=50_000, bandwidth_gbps=0.5)
        self.assertEqual(r['recommended_instance_type'], 'cache.r7g.xlarge')
        self.assertEqual(r['recommended_shards'], 1)
        self.assertEqual(r['ranked_by'], 'fewest nodes (no prices available)')


class NodeChoiceTest(unittest.TestCase):
    def test_a_small_workload_gets_a_small_node(self):
        # 0.68 GB, 1.3K ops/s, engine CPU 4% on 1 shard: the case the end-to-end run exposed,
        # where only r-family xlarge+ was considered.
        r = calc(memory_gb=0.68, ops_sec=1300, bandwidth_gbps=0.01, engine_cpu_pct=4.3, current_shards=1)
        self.assertEqual((r['recommended_instance_type'], r['recommended_shards']), ('cache.m8g.large', 1))
        self.assertEqual(r['ranked_by'], 'On-Demand monthly cost')
        self.assertAlmostEqual(r['recommended_monthly_cost_usd'], 0.1416 * 3 * 730, places=2)
        costs = [o['monthly_cost_usd'] for o in r['all_options']]
        self.assertEqual(costs, sorted(costs), 'all_options cheapest first')

    def test_burstable_only_when_allowed(self):
        tiny = dict(memory_gb=0.3, ops_sec=500, bandwidth_gbps=0.01)
        self.assertFalse(any(t.startswith('cache.t') for t in by_type(calc(**tiny))))
        r = calc(allow_burstable=True, **tiny)
        self.assertEqual(r['recommended_instance_type'], 'cache.t4g.micro')
        self.assertTrue(r['burstable_included'])

    def test_memory_bound_picks_the_cheapest_memory_per_dollar(self):
        # 50 GB: r8g.xlarge (23.7 GB usable) x3 is cheaper than 1 x r8g.4xlarge
        r = calc(memory_gb=50, ops_sec=1000, bandwidth_gbps=0.1)
        opts = by_type(r)
        self.assertEqual((opts['cache.r8g.xlarge']['shards'], opts['cache.r8g.4xlarge']['shards']), (3, 1))
        self.assertLess(opts['cache.r8g.xlarge']['monthly_cost_usd'], opts['cache.r8g.4xlarge']['monthly_cost_usd'])
        self.assertEqual(r['limited_by'], 'memory')
        self.assertTrue(r['recommended_instance_type'].startswith('cache.r8g'))

    def test_newest_generation_per_family_line_and_size(self):
        types = by_type(calc())
        self.assertIn('cache.m8g.large', types)
        self.assertNotIn('cache.m7g.large', types)
        self.assertNotIn('cache.r7g.xlarge', types)
        self.assertIn('cache.c8gn.large', types)
        self.assertNotIn('cache.c7gn.large', types)

    def test_newer_graviton_replaces_older_intel_of_the_same_family(self):
        types = by_type(calc())
        self.assertNotIn('cache.m5.large', types)
        self.assertIn('cache.m8g.large', types)
        self.assertNotIn('cache.t3.small', by_type(calc(allow_burstable=True)))
        self.assertIn('cache.t4g.small', by_type(calc(allow_burstable=True)))

    def test_data_tiering_and_previous_generation_are_left_out(self):
        types = by_type(calc())
        self.assertNotIn('cache.r6gd.xlarge', types)
        self.assertNotIn('cache.r5.large', types)

    def test_without_every_price_rank_by_node_count(self):
        partial = dict(CATALOG)
        partial['cache.r8g.xlarge'] = dict(partial['cache.r8g.xlarge'], hourly_usd=None)
        r = calc(memory_gb=50, ops_sec=1000, instance_types_data=partial)
        self.assertEqual(r['ranked_by'], 'fewest nodes (no prices available)')
        self.assertEqual(r['recommended_shards'], 1)


class RegionCatalogTest(unittest.TestCase):
    def tearDown(self):
        agent._CATALOG_CACHE.clear()

    def test_region_loads_the_full_catalog_and_ignores_a_trimmed_list(self):
        trimmed = {k: v for k, v in CATALOG.items() if k.startswith('cache.r8g')}
        with mock.patch.object(agent, 'get_elasticache_instance_types', return_value=CATALOG) as fetch:
            r = calc(memory_gb=0.68, ops_sec=1300, bandwidth_gbps=0.01, instance_types_data=trimmed,
                     region='us-east-2')
            calc(region='us-east-2')
        self.assertEqual(r['recommended_instance_type'], 'cache.m8g.large')
        self.assertEqual(fetch.call_count, 1, 'fetched once per region')
        self.assertGreater(r['node_types_considered'], len(trimmed))

    def test_failed_lookup_falls_back_to_the_given_list(self):
        trimmed = {k: v for k, v in CATALOG.items() if k.startswith('cache.r8g')}
        with mock.patch.object(agent, 'get_elasticache_instance_types', return_value={'error': 'no access'}):
            r = calc(memory_gb=0.68, ops_sec=1300, bandwidth_gbps=0.01, instance_types_data=trimmed,
                     region='eu-west-1')
        self.assertEqual(r['recommended_instance_type'], 'cache.r8g.large')


class NetworkTest(unittest.TestCase):
    def test_up_to_bandwidth_counts_only_part(self):
        # 10 Gbps: "Up to 12.5" counts 5 -> 2 shards; a fixed 25 counts 17.5 -> 1 shard
        r = calc(memory_gb=1, ops_sec=1000, bandwidth_gbps=10)
        opts = by_type(r)
        self.assertEqual(opts['cache.r8g.xlarge']['shards_by_dimension']['network'], 2)
        fixed = dict(CATALOG, **{'cache.c8gn.large': spec(2, 3.4, 25, 0.17, burst=False)})
        self.assertEqual(by_type(calc(memory_gb=1, ops_sec=1000, bandwidth_gbps=10,
                                      instance_types_data=fixed))['cache.c8gn.large']['shards'], 1)


class InstanceTypesTest(unittest.TestCase):
    def test_price_comes_from_the_plain_node_hour_sku(self):
        def item(usage, usd, memory='7.12 GiB'):
            return json.dumps({'product': {'attributes': {
                'instanceType': 'cache.m8g.large', 'usagetype': usage, 'memory': memory, 'vcpu': '2',
                'networkPerformance': 'Up to 12.5 Gigabit', 'instanceFamily': 'Standard',
                'currentGeneration': 'Yes'}},
                'terms': {'OnDemand': {'t': {'priceDimensions': {'d': {'pricePerUnit': {'USD': usd}}}}}}})

        class Pricing:
            def get_products(self, **kw):
                return {'PriceList': [item('USE2-SyncDurability-NodeUsage:cache.m8g.large', '0.0255'),
                                      item('USE2-NodeUsage:cache.m8g.large', '0.1416'),
                                      item('USE2-Outpost-NodeUsage:cache.m8g.large', '0.9')]}

        with mock.patch.object(agent, 'get_pricing_client', return_value=Pricing()), \
                mock.patch.object(agent, 'get_region_location_name', return_value='US East (Ohio)'):
            types = agent.get_elasticache_instance_types('us-east-2')
        m8g = types['cache.m8g.large']
        self.assertEqual(m8g['hourly_usd'], 0.1416)
        self.assertTrue(m8g['network_burst'])
        self.assertEqual((m8g['vcpu'], m8g['memory_gb']), (2, 7.12))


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

    def test_both_sources_are_reported(self):
        cluster = dict(self.BASE, summary_metric_peak_source='cloudwatch+live', summary_metric_peak_percentile='p99',
                       summary_metric_peak_window_days=28, summary_metric_peak_memory_gb=9.5,
                       summary_metric_peak_ops_sec=120_000.0, summary_metric_peak_engine_cpu_pct=60.0,
                       summary_metric_peak_sizing_from='memory_gb=cloudwatch, ops_sec=live',
                       summary_metric_cloudwatch_peak_ops_sec=80_000.0, summary_metric_live_peak_ops_sec=120_000.0)
        path = assessment(cluster)
        self.addCleanup(os.unlink, path)
        r = agent.parse_migration_assessment(path)
        self.assertIn('the higher of the two per metric (memory_gb=cloudwatch, ops_sec=live)', r['sizing_basis'])
        self.assertEqual(r['cloudwatch_peaks'], {'ops_sec': 80_000.0})
        self.assertEqual(r['live_window_peaks'], {'ops_sec': 120_000.0})
        self.assertEqual(r['ops_sec_for_sizing'], 120_000.0)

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
