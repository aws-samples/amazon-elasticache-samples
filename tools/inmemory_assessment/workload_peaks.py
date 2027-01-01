"""Workload peaks for sizing, from a pluggable metrics source.

Sizing needs the busiest moments of a workload, not its average over a short
window. Every source here returns the same thing: per-node time series of

    engine_cpu_pct         load on the engine's main thread, % of one core
    used_memory_bytes      memory used by the dataset
    ops_per_sec            commands processed per second
    net_in_bytes_per_sec   network bytes received per second
    net_out_bytes_per_sec  network bytes sent per second
    connections            connected clients

and cluster_peaks() turns them into the summary_metric_peak_* fields the
advisor sizes on.

Sources:
    LiveSampler      samples INFO on every node during the measurement window
    CloudWatchSource reads days or weeks of ElastiCache metrics (AWS/ElastiCache)

To add another observability backend, subclass MetricsSource, return the same
series, and register it in SOURCES.
"""
import datetime as dt
import ipaddress
import logging
import math
import re
import threading
import time

logger = logging.getLogger("inmemory_assessment")

SERIES = ('engine_cpu_pct', 'used_memory_bytes', 'ops_per_sec', 'net_in_bytes_per_sec',
          'net_out_bytes_per_sec', 'connections')
PEAK_PREFIX = 'summary_metric_peak_'


def summarize(values):
    """Samples -> count, p50, p95, p99 and max (None where there are no samples)."""
    vals = sorted(v for v in values if v is not None)
    if not vals:
        return {'samples': 0, 'p50': None, 'p95': None, 'p99': None, 'max': None}

    def pct(q):
        return vals[min(len(vals) - 1, max(0, math.ceil(q * len(vals)) - 1))]

    return {'samples': len(vals), 'p50': pct(0.50), 'p95': pct(0.95), 'p99': pct(0.99), 'max': vals[-1]}


class MetricsSource:
    """Interface for a metrics backend.

    collect() returns {node_id: {'role': 'primary'|'replica'|'', 'shard': shard_id,
    <series name>: [values]}} plus a dict describing the window (source,
    start, end, resolution).
    """
    name = 'base'

    def collect(self):  # pragma: no cover - interface
        raise NotImplementedError


# --------------------------------------------------------------------------- CloudWatch

ELASTICACHE_HOST = re.compile(r'\.cache\.amazonaws\.com(\.cn)?$', re.IGNORECASE)


def replication_group_from_host(host):
    """ElastiCache endpoint -> replication group id, or None.

    clustercfg.<rg>.<id>.<az>.cache.amazonaws.com   configuration endpoint
    master.<rg>... / replica.<rg>...                 primary / reader endpoint
    <rg>-0001-001.<rg>.<id>.<az>.cache.amazonaws.com node endpoint
    <rg>.<id>.ng.0001.<az>.cache.amazonaws.com      older primary endpoint
    """
    host = (host or '').strip().lower().rstrip('.')
    if not ELASTICACHE_HOST.search(host) or '.serverless.' in host:
        return None
    labels = host.split('.')
    if labels[0] in ('clustercfg', 'master', 'replica') and len(labels) > 1:
        return labels[1]
    if len(labels) > 2 and labels[2] == 'ng':
        return labels[0]
    if len(labels) > 1 and re.match(r'^.+-\d{4}-\d{3}$', labels[0]):
        return labels[1]
    return None


class CloudWatchSource(MetricsSource):
    """Reads per-node ElastiCache metrics for the last `days` days.

    Hourly Maximum of per-minute data keeps the busiest minute of every hour,
    so peaks survive long windows. Count and byte metrics are per minute and
    are divided by 60. Needs elasticache:DescribeReplicationGroups (or
    DescribeCacheClusters) and cloudwatch:GetMetricData.
    """
    name = 'cloudwatch'
    PERIOD = 3600
    QUERIES = [
        ('engine_cpu_pct', 'EngineCPUUtilization', 1.0),
        ('host_cpu_pct', 'CPUUtilization', 1.0),
        ('used_memory_bytes', 'BytesUsedForCache', 1.0),
        ('get_per_min', 'GetTypeCmds', 1.0),
        ('set_per_min', 'SetTypeCmds', 1.0),
        ('net_in_bytes_per_sec', 'NetworkBytesIn', 1 / 60.0),
        ('net_out_bytes_per_sec', 'NetworkBytesOut', 1 / 60.0),
        ('connections', 'CurrConnections', 1.0),
    ]

    def __init__(self, region, replication_group_id=None, cache_cluster_id=None, days=14,
                 session=None, now=None):
        if not (replication_group_id or cache_cluster_id):
            raise ValueError('CloudWatch needs a replication group id or a cache cluster id')
        if not 1 <= int(days) <= 90:
            raise ValueError('CloudWatch history must be 1 to 90 days')
        self.region = region
        self.replication_group_id = replication_group_id
        self.cache_cluster_id = cache_cluster_id
        self.days = int(days)
        self.now = now
        if session is None:
            import boto3
            session = boto3.Session()
        self.session = session

    def nodes(self, elasticache):
        """[(cache_cluster_id, cache_node_id, role, shard_id)]"""
        if self.replication_group_id:
            groups = elasticache.describe_replication_groups(
                ReplicationGroupId=self.replication_group_id)['ReplicationGroups']
            out = []
            for group in groups[0].get('NodeGroups', []):
                for member in group.get('NodeGroupMembers', []):
                    out.append((member['CacheClusterId'], member.get('CacheNodeId', '0001'),
                                member.get('CurrentRole', ''), group.get('NodeGroupId', '0001')))
            return out
        clusters = elasticache.describe_cache_clusters(
            CacheClusterId=self.cache_cluster_id, ShowCacheNodeInfo=True)['CacheClusters']
        return [(self.cache_cluster_id, n['CacheNodeId'], 'primary', '0001')
                for n in clusters[0].get('CacheNodes', [])] or [(self.cache_cluster_id, '0001', 'primary', '0001')]

    def collect(self):
        elasticache = self.session.client('elasticache', region_name=self.region)
        cloudwatch = self.session.client('cloudwatch', region_name=self.region)
        end = self.now or dt.datetime.now(dt.timezone.utc)
        start = end - dt.timedelta(days=self.days)
        members = self.nodes(elasticache)
        queries, index = [], {}
        for ccid, nid, role, shard in members:
            for field, metric, _ in self.QUERIES:
                qid = 'q{}'.format(len(queries))
                index[qid] = ('{}/{}'.format(ccid, nid), field)
                queries.append({'Id': qid, 'ReturnData': True, 'MetricStat': {
                    'Metric': {'Namespace': 'AWS/ElastiCache', 'MetricName': metric, 'Dimensions': [
                        {'Name': 'CacheClusterId', 'Value': ccid},
                        {'Name': 'CacheNodeId', 'Value': nid}]},
                    'Period': self.PERIOD, 'Stat': 'Maximum'}})
        raw = {qid: [] for qid in index}
        for i in range(0, len(queries), 500):  # GetMetricData limit
            kwargs = {'MetricDataQueries': queries[i:i + 500], 'StartTime': start, 'EndTime': end,
                      'ScanBy': 'TimestampAscending'}
            while True:
                resp = cloudwatch.get_metric_data(**kwargs)
                for result in resp.get('MetricDataResults', []):
                    raw[result['Id']].extend(zip(result.get('Timestamps', []), result.get('Values', [])))
                if not resp.get('NextToken'):
                    break
                kwargs['NextToken'] = resp['NextToken']
        scale = {field: s for field, _, s in self.QUERIES}
        series = {}
        for ccid, nid, role, shard in members:
            series['{}/{}'.format(ccid, nid)] = {'role': role, 'shard': shard}
        for qid, (node, field) in index.items():
            series[node][field] = [(ts, v * scale[field]) for ts, v in raw[qid]]
        out = {}
        for node, data in series.items():
            ops = {}
            for field in ('get_per_min', 'set_per_min'):
                for ts, v in data.get(field, []):
                    ops[ts] = ops.get(ts, 0.0) + v / 60.0
            engine = [v for _, v in data.get('engine_cpu_pct', [])]
            out[node] = {
                'role': data['role'], 'shard': data['shard'],
                # Older or small nodes without EngineCPUUtilization: host CPU, which also
                # counts background work, so it errs on the high side.
                'engine_cpu_pct': engine or [v for _, v in data.get('host_cpu_pct', [])],
                'engine_cpu_from_host': not engine,
                'cpu_method': 'EngineCPUUtilization' if engine else 'CPUUtilization',
                'used_memory_bytes': [v for _, v in data.get('used_memory_bytes', [])],
                'ops_per_sec': [ops[ts] for ts in sorted(ops)],
                'net_in_bytes_per_sec': [v for _, v in data.get('net_in_bytes_per_sec', [])],
                'net_out_bytes_per_sec': [v for _, v in data.get('net_out_bytes_per_sec', [])],
                'connections': [v for _, v in data.get('connections', [])],
            }
        window = {'source': 'cloudwatch', 'start': start.isoformat(), 'end': end.isoformat(),
                  'days': self.days, 'resolution': 'hourly maximum of per-minute data',
                  'region': self.region,
                  'cluster': self.replication_group_id or self.cache_cluster_id}
        return out, window


# --------------------------------------------------------------------------- live sampler

def _num(info, key):
    try:
        return float(info[key])
    except (KeyError, TypeError, ValueError):
        return None


def rates_between(before, after, seconds):
    """Two INFO snapshots -> one sample of every series."""
    def delta(key):
        b, a = _num(before, key), _num(after, key)
        if b is None or a is None or seconds <= 0 or a < b:
            return None
        return (a - b) / seconds

    # Main-thread load, best measure first:
    #  1. used_active_time_main_thread (Valkey 9.1+): time spent on work, not waiting. CPU
    #     time overstates load when I/O threads busy-wait.
    #  2. used_cpu_{sys,user}_main_thread: main-thread CPU time.
    #  3. used_cpu_{sys,user}: the whole process, background threads included (errs high).
    cpu, method = None, None
    active = delta('used_active_time_main_thread')
    if active is not None:
        cpu, method = active * 100, 'main_thread_active_time'
    if cpu is None:
        sys_rate, user_rate = delta('used_cpu_sys_main_thread'), delta('used_cpu_user_main_thread')
        if sys_rate is not None and user_rate is not None:
            cpu, method = (sys_rate + user_rate) * 100, 'main_thread_cpu'
    if cpu is None:
        sys_rate, user_rate = delta('used_cpu_sys'), delta('used_cpu_user')
        if sys_rate is not None and user_rate is not None:
            cpu, method = (sys_rate + user_rate) * 100, 'process_cpu'
    return {
        'cpu_method': method,
        'engine_cpu_pct': cpu,
        'used_memory_bytes': _num(after, 'used_memory'),
        'ops_per_sec': delta('total_commands_processed'),
        'net_in_bytes_per_sec': delta('total_net_input_bytes'),
        'net_out_bytes_per_sec': delta('total_net_output_bytes'),
        'connections': _num(after, 'connected_clients'),
    }


def parse_cluster_nodes(text):
    """CLUSTER NODES reply (raw text or redis-py's parsed dict) -> (addresses, roles, shard_of).

    Each line: <id> <ip:port@cport[,hostname]> <flags> <master-id> ... Nodes flagged
    fail, handshake or noaddr are skipped. A replica's shard is its primary's address.
    """
    rows = []
    if isinstance(text, dict):
        # redis-py parses the reply into {"ip:port@cport": {"node_id", "flags", "master_id", ...}}
        for address, info in text.items():
            rows.append((info.get('node_id', address), address, str(info.get('flags', '')).split(','),
                         info.get('master_id', '-')))
    else:
        if isinstance(text, bytes):
            text = text.decode('utf-8', 'replace')
        for line in (text or '').splitlines():
            parts = line.split()
            if len(parts) >= 4:
                rows.append((parts[0], parts[1], parts[2].split(','), parts[3]))
    nodes = {}
    for node_id, address, flags, master_id in rows:
        if {'fail', 'handshake', 'noaddr'} & set(flags):
            continue
        hostport = address.split('@', 1)[0]
        if hostport.startswith(':'):
            continue
        role = 'primary' if 'master' in flags else 'replica' if 'slave' in flags else ''
        nodes[node_id] = {'addr': hostport, 'role': role, 'master': master_id}
    addrs = [n['addr'] for n in nodes.values()]
    roles = {n['addr']: n['role'] for n in nodes.values()}
    shard_of = {}
    for n in nodes.values():
        primary = nodes.get(n['master']) if n['role'] == 'replica' else None
        shard_of[n['addr']] = primary['addr'] if primary else n['addr']
    return addrs, roles, shard_of


class LiveSampler(MetricsSource):
    """Samples INFO on every node every `interval` seconds while it runs.

    Runs in a background thread with its own synchronous connections, so it
    does not disturb the assessment's own before/after measurement.
    `connect(addr)` returns a client with an info() method.
    """
    name = 'live'

    def __init__(self, node_addresses, roles, connect, interval=10.0, clock=time.monotonic, discover=None):
        self.addrs = list(node_addresses)
        self.roles = dict(roles or {})
        self.connect = connect
        self.interval = max(1.0, float(interval))
        self.clock = clock
        # discover() -> (addresses, roles, shard_of): the full topology when the caller
        # only knows the entry node, for example CLUSTER NODES on a cluster.
        self.discover = discover
        self.samples = {a: [] for a in self.addrs}
        self.shard_of = {}
        self.errors = {}
        self.started = None
        self.stopped = None
        self._stop = threading.Event()
        self._thread = None

    def _map_shards(self, clients):
        """Replica -> its primary, from INFO replication."""
        primaries = [a for a in self.addrs if self.roles.get(a) != 'replica']
        for addr in self.addrs:
            self.shard_of[addr] = addr
        for addr, client in clients.items():
            if self.roles.get(addr) != 'replica':
                continue
            try:
                rep = client.info('replication')
                master = '{}:{}'.format(rep.get('master_host'), rep.get('master_port'))
                self.shard_of[addr] = master if master in primaries else addr
            except Exception as exc:  # noqa: BLE001
                self.errors[addr] = str(exc)[:200]

    def _run(self):
        clients, last = {}, {}
        discovered = False
        if self.discover:
            try:
                addrs, roles, shard_of = self.discover()
                if addrs:
                    self.addrs, self.roles = list(addrs), dict(roles)
                    self.shard_of.update(shard_of)
                    self.samples = {a: [] for a in self.addrs}
                    discovered = True
            except Exception as exc:  # noqa: BLE001
                self.errors['discover'] = str(exc)[:200]
        for addr in self.addrs:
            try:
                clients[addr] = self.connect(addr)
            except Exception as exc:  # noqa: BLE001
                self.errors[addr] = 'connect: {}'.format(str(exc)[:200])
        if not discovered:
            self._map_shards(clients)
        while True:
            now = self.clock()
            for addr, client in clients.items():
                try:
                    info = client.info()
                except Exception as exc:  # noqa: BLE001
                    self.errors[addr] = str(exc)[:200]
                    continue
                if addr in last:
                    t0, before = last[addr]
                    self.samples[addr].append(rates_between(before, info, now - t0))
                last[addr] = (now, info)
            if self._stop.wait(self.interval):
                break
        for addr, client in clients.items():
            try:
                client.close()
            except Exception as exc:  # noqa: BLE001 - closing is best effort
                logger.debug("closing sampler connection to %s: %s", addr, exc)

    def start(self):
        self.started = dt.datetime.now(dt.timezone.utc)
        self._thread = threading.Thread(target=self._run, name='peak-sampler', daemon=True)
        self._thread.start()
        return self

    def stop(self, timeout=30):
        self._stop.set()
        if self._thread:
            self._thread.join(timeout)
        self.stopped = dt.datetime.now(dt.timezone.utc)

    def collect(self):
        out = {}
        for addr in self.addrs:
            role = self.roles.get(addr, '')
            methods = sorted({s['cpu_method'] for s in self.samples[addr] if s.get('cpu_method')})
            data = {'role': role, 'shard': self.shard_of.get(addr, addr),
                    'engine_cpu_from_host': methods == ['process_cpu'], 'cpu_method': ','.join(methods)}
            for field in SERIES:
                data[field] = [s[field] for s in self.samples[addr] if s.get(field) is not None]
            out[addr] = data
        window = {'source': 'live', 'interval_seconds': self.interval,
                  'start': self.started.isoformat() if self.started else None,
                  'end': self.stopped.isoformat() if self.stopped else None,
                  'resolution': 'INFO every {:g} s'.format(self.interval)}
        if self.errors:
            window['errors'] = self.errors
        return out, window


# --------------------------------------------------------------------------- cluster peaks

def cluster_peaks(series, window, percentile='p99'):
    """Per-node series -> summary_metric_peak_* fields.

    The busiest shard is treated as typical: totals are busiest shard x shard
    count, so key skew is never averaged away. Memory uses the maximum; rates
    use the percentile.
    """
    if not series:
        return {}
    stats = {node: {f: summarize(d.get(f, [])) for f in SERIES} for node, d in series.items()}
    shards = {}
    for node, d in series.items():
        shards.setdefault(d.get('shard') or node, []).append(node)
    n_shards = len(shards)

    def node_val(node, field, which):
        return stats[node][field][which]

    def best(values):
        vals = [v for v in values if v is not None]
        return max(vals) if vals else None

    shard_mem = {s: best(node_val(n, 'used_memory_bytes', 'max') for n in nodes) for s, nodes in shards.items()}
    shard_ops = {}
    for s, nodes in shards.items():
        vals = [node_val(n, 'ops_per_sec', percentile) for n in nodes]
        shard_ops[s] = sum(v for v in vals if v is not None) if any(v is not None for v in vals) else None
    busiest_mem = best(shard_mem.values())
    busiest_ops = best(shard_ops.values())
    net = best(best([node_val(n, 'net_in_bytes_per_sec', percentile), node_val(n, 'net_out_bytes_per_sec', percentile)])
               for n in series)
    cpu_node = None
    cpu = None
    for n in series:
        v = node_val(n, 'engine_cpu_pct', percentile)
        if v is not None and (cpu is None or v > cpu):
            cpu, cpu_node = v, n
    samples = best(stats[n]['used_memory_bytes']['samples'] for n in series) or 0
    out = {
        'source': window.get('source'),
        'percentile': percentile,
        'samples_per_node': samples,
        'window_start': window.get('start'),
        'window_end': window.get('end'),
        'resolution': window.get('resolution'),
        'shards': n_shards,
        'memory_gb_busiest_shard': None if busiest_mem is None else round(busiest_mem / 1e9, 4),
        'memory_gb': None if busiest_mem is None else round(busiest_mem * n_shards / 1e9, 4),
        'ops_sec_busiest_shard': None if busiest_ops is None else round(busiest_ops, 1),
        'ops_sec': None if busiest_ops is None else round(busiest_ops * n_shards, 1),
        'engine_cpu_pct': None if cpu is None else round(cpu, 2),
        'engine_cpu_node': cpu_node,
        'engine_cpu_from_host_cpu': bool(cpu_node and series[cpu_node].get('engine_cpu_from_host')),
        'engine_cpu_method': series[cpu_node].get('cpu_method') if cpu_node else None,
        'network_gbps_busiest_node': None if net is None else round(net * 8 / 1e9, 4),
        'network_gbps': None if net is None else round(net * 8 * n_shards / 1e9, 4),
        'connections_max': best(node_val(n, 'connections', 'max') for n in series),
    }
    if window.get('days'):
        out['window_days'] = window['days']
    if window.get('errors'):
        out['sampler_errors'] = '; '.join('{}: {}'.format(k, v) for k, v in sorted(window['errors'].items()))
    return {PEAK_PREFIX + k: v for k, v in out.items()}


CLOUDWATCH_PREFIX = 'summary_metric_cloudwatch_peak_'
LIVE_PREFIX = 'summary_metric_live_peak_'
# (busiest-shard or busiest-node field, cluster-total field or None)
_COMBINED = [('memory_gb_busiest_shard', 'memory_gb'), ('ops_sec_busiest_shard', 'ops_sec'),
             ('engine_cpu_pct', None), ('network_gbps_busiest_node', 'network_gbps'),
             ('connections_max', None)]


def combine_peaks(cloudwatch, live):
    """CloudWatch and live-window peaks -> sizing peaks, the higher of the two per metric.

    Both sets are kept for the report, under summary_metric_cloudwatch_peak_* and
    summary_metric_live_peak_*. CloudWatch history catches peaks outside the window; the
    live samples catch a spike inside it that an hourly maximum from CloudWatch has not yet
    published. Cluster totals are recomputed as busiest shard x the CloudWatch shard count,
    which comes from the ElastiCache API rather than from the nodes the tool reached.
    """
    def strip(peaks):
        return {k[len(PEAK_PREFIX):]: v for k, v in peaks.items() if k.startswith(PEAK_PREFIX)}

    cw, lv = strip(cloudwatch), strip(live)
    if not lv or lv.get('memory_gb') is None:
        return dict(cloudwatch)
    out = dict(cw)
    shards = cw.get('shards') or lv.get('shards') or 1
    drivers = []
    for field, total in _COMBINED:
        a, b = cw.get(field), lv.get(field)
        if a is None and b is None:
            continue
        use_live = a is None or (b is not None and b > a)
        out[field] = b if use_live else a
        name = field.replace('_busiest_shard', '').replace('_busiest_node', '')
        drivers.append('{}={}'.format(name, 'live' if use_live else 'cloudwatch'))
        if total:
            out[total] = round(out[field] * shards, 4)
        if field == 'engine_cpu_pct':
            src = lv if use_live else cw
            for k in ('engine_cpu_node', 'engine_cpu_method', 'engine_cpu_from_host_cpu'):
                out[k] = src.get(k)
    out['source'] = 'cloudwatch+live'
    out['shards'] = shards
    out['sizing_from'] = ', '.join(drivers)
    result = {PEAK_PREFIX + k: v for k, v in out.items()}
    result.update({CLOUDWATCH_PREFIX + k: v for k, v in cw.items()})
    result.update({LIVE_PREFIX + k: v for k, v in lv.items()})
    return result


def is_ip(host):
    try:
        ipaddress.ip_address(host)
        return True
    except ValueError:
        return False


SOURCES = {'cloudwatch': CloudWatchSource}
