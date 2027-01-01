import datetime as dt
import os
import sys
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import workload_peaks as wp  # noqa: E402


class SummarizeTest(unittest.TestCase):
    def test_percentiles(self):
        s = wp.summarize(list(range(1, 101)) + [None])
        self.assertEqual((s['samples'], s['p50'], s['p95'], s['p99'], s['max']), (100, 50, 95, 99, 100))

    def test_empty(self):
        self.assertEqual(wp.summarize([])['p99'], None)


class EndpointTest(unittest.TestCase):
    def test_replication_group_from_host(self):
        cases = {
            'clustercfg.orders.abc123.use1.cache.amazonaws.com': 'orders',
            'master.orders.abc123.use1.cache.amazonaws.com': 'orders',
            'replica.orders.abc123.use1.cache.amazonaws.com': 'orders',
            'orders-0001-001.orders.abc123.use1.cache.amazonaws.com': 'orders',
            'orders.abc123.ng.0001.use1.cache.amazonaws.com': 'orders',
            'CLUSTERCFG.Orders.abc123.cnn1.cache.amazonaws.com.cn': 'orders',
            'my-cache-abc.serverless.use1.cache.amazonaws.com': None,
            'redis.internal.example.com': None,
            '10.0.0.12': None,
            '': None,
        }
        for host, want in cases.items():
            self.assertEqual(wp.replication_group_from_host(host), want, host)

    def test_is_ip(self):
        self.assertTrue(wp.is_ip('10.0.0.1'))
        self.assertTrue(wp.is_ip('::1'))
        self.assertFalse(wp.is_ip('redis.example.com'))


class RatesTest(unittest.TestCase):
    def info(self, **kw):
        base = {'used_cpu_sys_main_thread': 0.0, 'used_cpu_user_main_thread': 0.0, 'used_cpu_sys': 0.0,
                'used_cpu_user': 0.0, 'used_memory': 1000, 'total_commands_processed': 0,
                'total_net_input_bytes': 0, 'total_net_output_bytes': 0, 'connected_clients': 3}
        base.update(kw)
        return base

    def test_main_thread_cpu_and_counters(self):
        before = self.info()
        after = self.info(used_cpu_sys_main_thread=2.0, used_cpu_user_main_thread=3.0, used_cpu_sys=8.0,
                          used_cpu_user=8.0, used_memory=5000, total_commands_processed=10000,
                          total_net_input_bytes=1_000_000, total_net_output_bytes=4_000_000,
                          connected_clients=7)
        r = wp.rates_between(before, after, 10)
        self.assertAlmostEqual(r['engine_cpu_pct'], 50.0, msg='main thread only, not the I/O threads')
        self.assertEqual(r['cpu_method'], 'main_thread_cpu')
        self.assertEqual((r['ops_per_sec'], r['net_in_bytes_per_sec'], r['net_out_bytes_per_sec']),
                         (1000, 100_000, 400_000))
        self.assertEqual((r['used_memory_bytes'], r['connections']), (5000, 7))

    def test_active_time_is_preferred_over_cpu_time(self):
        before = self.info(used_active_time_main_thread=1.0)
        after = self.info(used_active_time_main_thread=3.0, used_cpu_sys_main_thread=9.0, used_cpu_user_main_thread=0.0)
        r = wp.rates_between(before, after, 10)
        self.assertAlmostEqual(r['engine_cpu_pct'], 20.0)
        self.assertEqual(r['cpu_method'], 'main_thread_active_time')

    def test_falls_back_to_process_cpu(self):
        before = {'used_cpu_sys': 1.0, 'used_cpu_user': 1.0}
        after = {'used_cpu_sys': 2.0, 'used_cpu_user': 3.0}
        r = wp.rates_between(before, after, 10)
        self.assertAlmostEqual(r['engine_cpu_pct'], 30.0)
        self.assertEqual(r['cpu_method'], 'process_cpu')

    def test_counter_reset_and_missing_values_are_skipped(self):
        r = wp.rates_between(self.info(total_commands_processed=500), self.info(total_commands_processed=10), 10)
        self.assertIsNone(r['ops_per_sec'])
        self.assertIsNone(wp.rates_between({}, {}, 10)['engine_cpu_pct'])
        self.assertIsNone(wp.rates_between(self.info(), self.info(), 0)['ops_per_sec'])


class FakeNode:
    """INFO counters that grow by fixed amounts on every call."""

    def __init__(self, ops_step, cpu_step, mem, master=None, fail_info=False):
        self.calls = 0
        self.ops_step, self.cpu_step, self.mem, self.master = ops_step, cpu_step, mem, master
        self.fail_info = fail_info
        self.closed = False

    def info(self, section=None):
        if section == 'replication':
            host, port = (self.master or ':').split(':')
            return {'role': 'slave' if self.master else 'master', 'master_host': host, 'master_port': port}
        if self.fail_info:
            raise ConnectionError('boom')
        self.calls += 1
        return {'used_cpu_sys_main_thread': self.cpu_step * self.calls, 'used_cpu_user_main_thread': 0,
                'used_memory': self.mem, 'total_commands_processed': self.ops_step * self.calls,
                'total_net_input_bytes': 100 * self.calls, 'total_net_output_bytes': 200 * self.calls,
                'connected_clients': 4}

    def close(self):
        self.closed = True


class Clock:
    def __init__(self):
        self.t = 0.0

    def __call__(self):
        self.t += 10.0
        return self.t


CLUSTER_NODES = '''\
a1 10.0.0.1:6379@16379 myself,master - 0 0 1 connected 0-8191
b1 10.0.0.2:6379@16379,node-b.example master - 0 1 2 connected 8192-16383
a2 10.0.0.3:6379@16379 slave a1 0 2 1 connected
b2 10.0.0.4:6379@16379 slave b1 0 3 2 connected
x9 10.0.0.9:6379@16379 slave,fail b1 0 3 2 disconnected
h1 :0@0 master,noaddr - 0 0 0 disconnected
'''


class ClusterNodesTest(unittest.TestCase):
    def test_parse(self):
        addrs, roles, shard_of = wp.parse_cluster_nodes(CLUSTER_NODES)
        self.assertEqual(addrs, ['10.0.0.1:6379', '10.0.0.2:6379', '10.0.0.3:6379', '10.0.0.4:6379'])
        self.assertEqual(roles['10.0.0.3:6379'], 'replica')
        self.assertEqual(shard_of['10.0.0.3:6379'], '10.0.0.1:6379')
        self.assertEqual(shard_of['10.0.0.4:6379'], '10.0.0.2:6379')
        self.assertEqual(shard_of['10.0.0.2:6379'], '10.0.0.2:6379')

    def test_parse_redis_py_dict_form(self):
        parsed = {'10.0.0.1:6379@16379': {'node_id': 'a1', 'flags': 'myself,master', 'master_id': '-'},
                  '10.0.0.3:6379@16379': {'node_id': 'a2', 'flags': 'slave', 'master_id': 'a1'},
                  '10.0.0.9:6379@16379': {'node_id': 'z', 'flags': 'master,fail', 'master_id': '-'}}
        addrs, roles, shard_of = wp.parse_cluster_nodes(parsed)
        self.assertEqual(addrs, ['10.0.0.1:6379', '10.0.0.3:6379'])
        self.assertEqual(shard_of['10.0.0.3:6379'], '10.0.0.1:6379')
        self.assertEqual(wp.parse_cluster_nodes(CLUSTER_NODES.encode())[0][:2], ['10.0.0.1:6379', '10.0.0.2:6379'])

    def test_sampler_uses_discovered_topology(self):
        nodes = {a: FakeNode(100, 0.1, 1e9) for a in wp.parse_cluster_nodes(CLUSTER_NODES)[0]}
        sampler = wp.LiveSampler(['10.0.0.1:6379'], {'10.0.0.1:6379': 'primary'}, lambda a: nodes[a], interval=1,
                                 clock=Clock(), discover=lambda: wp.parse_cluster_nodes(CLUSTER_NODES))
        sampler._stop.set()
        sampler._run()
        series, window = sampler.collect()
        self.assertEqual(sorted(series), sorted(nodes))
        self.assertEqual(series['10.0.0.4:6379']['shard'], '10.0.0.2:6379')
        self.assertEqual(wp.cluster_peaks(series, window)[wp.PEAK_PREFIX + 'shards'], 2)

    def test_failed_discovery_keeps_the_entry_node(self):
        def broken():
            raise RuntimeError('CLUSTER NODES not allowed')
        nodes = {'a:1': FakeNode(100, 0.1, 1e9)}
        sampler = wp.LiveSampler(['a:1'], {'a:1': 'primary'}, lambda a: nodes[a], interval=1, clock=Clock(),
                                 discover=broken)
        sampler._stop.set()
        sampler._run()
        series, window = sampler.collect()
        self.assertEqual(list(series), ['a:1'])
        self.assertIn('discover', window['errors'])


class LiveSamplerTest(unittest.TestCase):
    def run_sampler(self, nodes, roles, rounds=5):
        sampler = wp.LiveSampler(list(nodes), roles, lambda a: nodes[a], interval=1, clock=Clock())
        sampler.interval = 0.001
        original = sampler._stop.wait
        count = {'n': 0}

        def wait(timeout):
            count['n'] += 1
            return count['n'] >= rounds or original(0)

        sampler._stop.wait = wait
        sampler._run()
        return sampler

    def test_samples_and_maps_replicas_to_their_primary(self):
        nodes = {'10.0.0.1:6379': FakeNode(5000, 1.0, 2e9), '10.0.0.2:6379': FakeNode(1000, 0.5, 2e9, master='10.0.0.1:6379'),
                 '10.0.0.3:6379': FakeNode(9000, 3.0, 5e9)}
        roles = {'10.0.0.1:6379': 'primary', '10.0.0.2:6379': 'replica', '10.0.0.3:6379': 'primary'}
        sampler = self.run_sampler(nodes, roles)
        series, window = sampler.collect()
        self.assertEqual(series['10.0.0.2:6379']['shard'], '10.0.0.1:6379')
        self.assertEqual(len(series['10.0.0.1:6379']['ops_per_sec']), 4, '5 snapshots -> 4 samples')
        self.assertAlmostEqual(series['10.0.0.3:6379']['engine_cpu_pct'][0], 30.0)
        self.assertTrue(all(n.closed for n in nodes.values()))
        self.assertEqual(window['source'], 'live')
        peaks = wp.cluster_peaks(series, window)
        p = wp.PEAK_PREFIX
        self.assertEqual(peaks[p + 'shards'], 2)
        self.assertEqual(peaks[p + 'memory_gb_busiest_shard'], 5.0)
        self.assertEqual(peaks[p + 'memory_gb'], 10.0, 'busiest shard x shard count')
        self.assertEqual(peaks[p + 'ops_sec_busiest_shard'], 900.0)
        self.assertEqual(peaks[p + 'engine_cpu_node'], '10.0.0.3:6379')
        self.assertEqual(peaks[p + 'engine_cpu_method'], 'main_thread_cpu')

    def test_a_failing_node_is_reported_not_fatal(self):
        nodes = {'a:1': FakeNode(100, 0.1, 1e9), 'b:1': FakeNode(100, 0.1, 1e9, fail_info=True)}
        sampler = self.run_sampler(nodes, {'a:1': 'primary', 'b:1': 'primary'})
        series, window = sampler.collect()
        self.assertIn('b:1', window['errors'])
        self.assertEqual(series['b:1']['ops_per_sec'], [])
        self.assertIn(wp.PEAK_PREFIX + 'sampler_errors', wp.cluster_peaks(series, window))

    def test_start_and_stop_in_a_thread(self):
        nodes = {'a:1': FakeNode(100, 0.1, 1e9)}
        sampler = wp.LiveSampler(nodes, {'a:1': 'primary'}, lambda a: nodes[a], interval=1).start()
        sampler.stop()
        self.assertFalse(sampler._thread.is_alive())
        self.assertIsNotNone(sampler.collect()[1]['end'])


class FakeElastiCache:
    def describe_replication_groups(self, ReplicationGroupId):
        return {'ReplicationGroups': [{'NodeGroups': [
            {'NodeGroupId': '0001', 'NodeGroupMembers': [
                {'CacheClusterId': 'rg-0001-001', 'CacheNodeId': '0001', 'CurrentRole': 'primary'},
                {'CacheClusterId': 'rg-0001-002', 'CacheNodeId': '0001', 'CurrentRole': 'replica'}]},
            {'NodeGroupId': '0002', 'NodeGroupMembers': [
                {'CacheClusterId': 'rg-0002-001', 'CacheNodeId': '0001', 'CurrentRole': 'primary'}]}]}]}

    def describe_cache_clusters(self, CacheClusterId, ShowCacheNodeInfo):
        return {'CacheClusters': [{'CacheNodes': [{'CacheNodeId': '0001'}]}]}


class FakeCloudWatch:
    """Two pages per batch. rg-0002-001 has no EngineCPUUtilization."""

    def __init__(self):
        self.calls = []

    def get_metric_data(self, **kw):
        self.calls.append(kw)
        ts = [dt.datetime(2026, 1, 1, h, tzinfo=dt.timezone.utc) for h in range(2)]
        out = []
        for q in kw['MetricDataQueries']:
            metric = q['MetricStat']['Metric']
            node = metric['Dimensions'][0]['Value']
            name = metric['MetricName']
            if name == 'EngineCPUUtilization' and node == 'rg-0002-001':
                out.append({'Id': q['Id'], 'Timestamps': [], 'Values': []})
                continue
            values = {'EngineCPUUtilization': [20.0, 40.0], 'CPUUtilization': [10.0, 70.0],
                      'BytesUsedForCache': [3e9, 4e9], 'GetTypeCmds': [600_000.0, 1_200_000.0],
                      'SetTypeCmds': [60_000.0, 120_000.0], 'NetworkBytesIn': [6e8, 1.2e9],
                      'NetworkBytesOut': [6e9, 1.2e10], 'CurrConnections': [10.0, 25.0]}[name]
            half = 'NextToken' in kw
            out.append({'Id': q['Id'], 'Timestamps': ts[1:] if half else ts[:1],
                        'Values': values[1:] if half else values[:1]})
        resp = {'MetricDataResults': out}
        if 'NextToken' not in kw:
            resp['NextToken'] = 'page2'
        return resp


class FakeSession:
    def __init__(self):
        self.cw = FakeCloudWatch()

    def client(self, name, region_name=None):
        return FakeElastiCache() if name == 'elasticache' else self.cw


class CloudWatchTest(unittest.TestCase):
    def collect(self):
        session = FakeSession()
        now = dt.datetime(2026, 1, 15, tzinfo=dt.timezone.utc)
        series, window = wp.CloudWatchSource('us-east-1', replication_group_id='rg', days=14,
                                             session=session, now=now).collect()
        return session, series, window

    def test_series_are_scaled_per_second_and_paged(self):
        session, series, window = self.collect()
        node = series['rg-0001-001/0001']
        self.assertEqual((node['role'], node['shard']), ('primary', '0001'))
        self.assertEqual(node['ops_per_sec'], [11_000.0, 22_000.0], '(get+set) per minute / 60')
        self.assertEqual(node['net_out_bytes_per_sec'], [1e8, 2e8])
        self.assertEqual(node['engine_cpu_pct'], [20.0, 40.0])
        self.assertEqual(len(session.cw.calls), 2, 'NextToken followed')
        q = session.cw.calls[0]['MetricDataQueries'][0]['MetricStat']
        self.assertEqual((q['Period'], q['Stat']), (3600, 'Maximum'))
        self.assertEqual(window['days'], 14)
        self.assertEqual(session.cw.calls[0]['StartTime'], dt.datetime(2026, 1, 1, tzinfo=dt.timezone.utc))

    def test_host_cpu_when_engine_cpu_is_missing(self):
        _, series, window = self.collect()
        self.assertEqual(series['rg-0002-001/0001']['engine_cpu_pct'], [10.0, 70.0])
        peaks = wp.cluster_peaks(series, window)
        p = wp.PEAK_PREFIX
        self.assertEqual(peaks[p + 'engine_cpu_node'], 'rg-0002-001/0001')
        self.assertTrue(peaks[p + 'engine_cpu_from_host_cpu'])
        self.assertEqual(peaks[p + 'source'], 'cloudwatch')
        self.assertEqual(peaks[p + 'window_days'], 14)

    def test_cluster_peaks_from_cloudwatch(self):
        _, series, window = self.collect()
        p = wp.PEAK_PREFIX
        peaks = wp.cluster_peaks(series, window)
        self.assertEqual(peaks[p + 'shards'], 2)
        self.assertEqual(peaks[p + 'memory_gb'], 8.0)
        # busiest shard: primary 22K + replica 22K = 44K ops/s at p99, x 2 shards
        self.assertEqual(peaks[p + 'ops_sec_busiest_shard'], 44_000.0)
        self.assertEqual(peaks[p + 'ops_sec'], 88_000.0)
        self.assertEqual(peaks[p + 'network_gbps_busiest_node'], 1.6)

    def test_batches_of_500_queries(self):
        class Big(FakeElastiCache):
            def describe_replication_groups(self, ReplicationGroupId):
                return {'ReplicationGroups': [{'NodeGroups': [
                    {'NodeGroupId': str(i), 'NodeGroupMembers': [{'CacheClusterId': 'n{}'.format(i),
                                                                  'CacheNodeId': '0001'}]} for i in range(70)]}]}

        session = FakeSession()
        session.client = lambda name, region_name=None: Big() if name == 'elasticache' else session.cw
        wp.CloudWatchSource('us-east-1', replication_group_id='rg', session=session).collect()
        first_pages = [c for c in session.cw.calls if 'NextToken' not in c]
        self.assertEqual([len(c['MetricDataQueries']) for c in first_pages], [500, 60])

    def test_arguments_are_checked(self):
        with self.assertRaises(ValueError):
            wp.CloudWatchSource('us-east-1', session=FakeSession())
        with self.assertRaises(ValueError):
            wp.CloudWatchSource('us-east-1', replication_group_id='rg', days=91, session=FakeSession())

    def test_single_cache_cluster(self):
        src = wp.CloudWatchSource('us-east-1', cache_cluster_id='solo', session=FakeSession())
        self.assertEqual(src.nodes(FakeElastiCache()), [('solo', '0001', 'primary', '0001')])

    def test_registry(self):
        self.assertIs(wp.SOURCES['cloudwatch'], wp.CloudWatchSource)


def peaks(**kw):
    return {wp.PEAK_PREFIX + k: v for k, v in kw.items()}


class CombineTest(unittest.TestCase):
    P, CW, LV = wp.PEAK_PREFIX, wp.CLOUDWATCH_PREFIX, wp.LIVE_PREFIX

    def cw(self):
        return peaks(source='cloudwatch', shards=3, window_days=28, memory_gb_busiest_shard=5.0, memory_gb=15.0,
                     ops_sec_busiest_shard=40_000.0, ops_sec=120_000.0, engine_cpu_pct=55.0,
                     engine_cpu_node='rg-0001-001/0001', engine_cpu_method='EngineCPUUtilization',
                     network_gbps_busiest_node=0.8, network_gbps=2.4, connections_max=300)

    def test_higher_of_the_two_per_metric(self):
        live = peaks(source='live', shards=3, memory_gb_busiest_shard=5.2, memory_gb=15.6,
                     ops_sec_busiest_shard=90_000.0, ops_sec=270_000.0, engine_cpu_pct=30.0,
                     engine_cpu_node='10.0.0.1:6379', engine_cpu_method='main_thread_cpu',
                     network_gbps_busiest_node=0.5, network_gbps=1.5, connections_max=310)
        out = wp.combine_peaks(self.cw(), live)
        P = self.P
        self.assertEqual(out[P + 'source'], 'cloudwatch+live')
        self.assertEqual((out[P + 'memory_gb_busiest_shard'], out[P + 'memory_gb']), (5.2, 15.6))
        self.assertEqual((out[P + 'ops_sec_busiest_shard'], out[P + 'ops_sec']), (90_000.0, 270_000.0))
        self.assertEqual((out[P + 'engine_cpu_pct'], out[P + 'engine_cpu_method']), (55.0, 'EngineCPUUtilization'))
        self.assertEqual(out[P + 'network_gbps'], 2.4)
        self.assertEqual(out[P + 'sizing_from'],
                         'memory_gb=live, ops_sec=live, engine_cpu_pct=cloudwatch, network_gbps=cloudwatch, '
                         'connections_max=live')
        self.assertEqual(out[self.CW + 'ops_sec'], 120_000.0, 'CloudWatch set kept as it was')
        self.assertEqual(out[self.LV + 'ops_sec'], 270_000.0, 'live set kept as it was')
        self.assertEqual(out[P + 'window_days'], 28)

    def test_totals_use_the_cloudwatch_shard_count(self):
        live = peaks(source='live', shards=1, memory_gb_busiest_shard=6.0, memory_gb=6.0)
        out = wp.combine_peaks(self.cw(), live)
        self.assertEqual((out[self.P + 'shards'], out[self.P + 'memory_gb']), (3, 18.0))

    def test_missing_live_values_keep_cloudwatch(self):
        live = peaks(source='live', shards=3, memory_gb_busiest_shard=1.0, memory_gb=3.0, engine_cpu_pct=None)
        out = wp.combine_peaks(self.cw(), live)
        self.assertEqual(out[self.P + 'engine_cpu_pct'], 55.0)
        self.assertEqual(out[self.P + 'memory_gb'], 15.0)

    def test_no_live_samples_returns_cloudwatch_unchanged(self):
        self.assertEqual(wp.combine_peaks(self.cw(), {}), self.cw())
        self.assertEqual(wp.combine_peaks(self.cw(), peaks(source='live', memory_gb=None)), self.cw())


if __name__ == '__main__':
    unittest.main()
