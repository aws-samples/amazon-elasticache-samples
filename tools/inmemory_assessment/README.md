# In-Memory Assessment Tool

## 1. Purpose

This tool scans a running Valkey or Redis OSS deployment and produces a starting point and best
practices for moving it to Amazon ElastiCache for Valkey, along with an estimated cost.

It works in two stages:

**Assessment.** Connects to each node and collects `INFO` (memory, stats, commandstats,
replication, keyspace, clients) twice — once at the start and once after a user-defined
measurement window. From the difference between the two snapshots it derives operations per
second, network bandwidth, memory usage, average payload size, and the set of commands the
workload actually ran. It prints a summary and writes CSV and JSON reports. This stage is
read-only: no data is written or modified.

**Sizing on peaks.** A cache has to carry its busiest moments, so sizing uses peaks rather than
the window average. While the window runs, the tool samples `INFO` on every node (every 10
seconds by default) and records p99 ops/sec, main-thread engine CPU, network and peak memory
(`summary_metric_peak_*` in the reports). For an ElastiCache source, `--metrics-source cloudwatch`
sizes on days or weeks of CloudWatch history instead, so peaks outside the window count too.
See [Sizing peaks and CloudWatch](#sizing-peaks-and-cloudwatch).

**AI recommendation.** Feeds that assessment to an agent running on Amazon Bedrock, which
combines it with live AWS pricing and instance data to produce an HTML report covering
deployment type (serverless or node-based), cluster configuration options, engine version and
command compatibility, security, high availability, resilience testing, monitoring, migration
approach, and cost optimization.

Cost figures are **estimates**, not quotes. They come from public on-demand rates and from the
workload observed during the measurement window, and they exclude data transfer, backups, and
other associated charges. Treat them as a planning starting point and validate against the AWS
Pricing Calculator.

The two stages can be run together with `run_migration_advisor.sh`, or independently — the
assessment alone if you only need the workload metrics.

**Works with**: Self-managed Valkey and Redis OSS, wherever they run — on AWS, on-premises, or any
other hosting provider — as long as you can reach the individual nodes directly.

**Experimental support**: ElastiCache node-based clusters.

**Does not work with** deployments that put a proxy between the client and the cache. The proxy
hides the backend nodes, so `INFO` returns proxy-level rather than per-node data and the tool
cannot collect the node metrics it needs. If you connect through a proxy layer and do not have
direct access to the individual nodes, this tool will not produce a usable assessment.

**Requires** (for the AI recommendation stage): AWS credentials with access to Amazon Bedrock
and the Pricing API, and model access enabled in your chosen region.

This tool is not affiliated with Redis, Ltd.

### Caveats

There is no single right way to collect metrics against all versions of Valkey and Redis OSS. Between versions of each engine there are bugs that appear and are fixed, metrics that appear and are fixed, and metrics are sometimes calculated differently. This tool is a best effort to work around many (but not all) of these.

Consider the fact that primary nodes can serve both write requests and read requests. They can also replicate data to one or more replica nodes. Trying to map the network bandwidth against both read-based and write-based commands is difficult.

## 2. Installation

### Clone the repository and change into the assessment directory

```sh
git clone https://github.com/aws-samples/amazon-elasticache-samples.git
cd amazon-elasticache-samples/tools/inmemory_assessment
```

### Create a Python environment and install the application

The wrapper script auto-detects a virtual environment at `.venv/` in this
directory. Creating it there means both the assessment and the AI agent run
from a single interpreter:

```sh
python3.11 -m venv .venv
./.venv/bin/pip install -r requirements.txt
./.venv/bin/pip install -r agent/requirements.txt
```

Alternatively, install the package to get the `inmemory_assessment` command on your `PATH`. Note
this installs the **assessment stage only** — `setup.py` does not include the agent's
dependencies, so if you also want the AI recommendation stage you must install
`agent/requirements.txt` into the same environment:

```sh
python -m venv venv
source venv/bin/activate
pip install .
pip install -r agent/requirements.txt   # only if you want the AI recommendation stage
```

### Install AI Migration Advisor dependencies

Required if using the wrapper script or AI agent. Already covered by the
`agent/requirements.txt` step above; to install manually:

```sh
pip install strands-agents boto3
```

Also requires AWS credentials with Bedrock and Pricing API access.

### Interpreter selection

`run_migration_advisor.sh` resolves the Python interpreter in this order:

1. `PYTHON_BIN` environment variable, if set
2. `.venv/bin/python` in this directory, if present
3. `python3` on `PATH`

Both the assessment and the agent must run under an interpreter that has
*both* dependency sets installed (`redis`/`typer`/`rich` **and**
`strands-agents`/`boto3`). To override:

```sh
PYTHON_BIN=/path/to/python ./run_migration_advisor.sh --host <host> --port 6379
```

## 3. Execution

### Recommended: Assess + AI Recommendations (one command)

The wrapper script runs the assessment and then generates an AI-powered ElastiCache for Valkey deployment recommendation:

```bash
# Assess + recommend in one step
./run_migration_advisor.sh --host <redis-host> --port 6379 --region us-west-2

# With authentication
./run_migration_advisor.sh --host <redis-host> --port 6379 --user myuser --password mypass --tls --region us-west-2

# Use an existing assessment JSON (skip assessment step)
./run_migration_advisor.sh --file /tmp/assessment-20251007-231314.json --region us-east-1

# Choose the Bedrock model and name the output file
./run_migration_advisor.sh --host <redis-host> --model global.anthropic.claude-sonnet-5 --output my-report.html
```

Run `./run_migration_advisor.sh --help` for all options: `--host`, `--port`, `--user`,
`--password`, `--tls`, `--tls-ca-file`, `--duration`, `--file`, `--region`, `--output`, `--model`,
`--metrics-source`, `--history-days`, `--replication-group-id`, `--aws-profile`.

This produces an HTML report with deployment options, estimated costs, and migration steps.

The wrapper's assessment step writes its JSON to `/tmp/assessment-<timestamp>.json` and prints the
path — use that path with `--file` if you want to re-run only the recommendation stage.

**Duration defaults differ between the two entry points:** the wrapper defaults to **300 seconds
(5 minutes)** to capture representative workload metrics, while the standalone assessment command
defaults to **120 seconds**. Use `--duration` to override either (e.g. `--duration 60` while
testing).

See [agent/README.md](agent/README.md) for details.

### Alternative: Assessment only

If you only need the workload assessment (to send someone who has access to Bedrock to generate AI recommendations):

```sh
inmemory_assessment --host <redis-host> --port 6379 --duration 120
```

Run `inmemory_assessment --help` for all options:

```
 Usage: inmemory_assessment [OPTIONS]

 A workload assessment tool for Valkey and Redis OSS clusters.


╭─ Options ────────────────────────────────────────────────────────────────────────────────────────────────────────────╮
│ --host                          TEXT     Hostname or IP address [default: localhost]                                 │
│ --port                          INTEGER  Port (default: 6379) [default: 6379]                                        │
│ --user                          TEXT     Username (optional, for authenticated ElastiCache) [default: None]          │
│ --password                      TEXT     Password (default: '')                                                      │
│ --tls             --no-tls               Enable TLS/SSL [default: no-tls]                                            │
│ --output                        TEXT     CSV output filename (defaults to output/ directory)                         │
│                                          [default: output/output_20250821_224840.csv]                                │
│ --json-output                   TEXT     JSON output filename (defaults to CSV filename with .json extension)        │
│                                          [default: None]                                                             │
│ --duration                      INTEGER  Duration in seconds to collect performance metrics (default: 120 seconds)   │
│                                          [default: 120]                                                              │
│ --log-level                     TEXT     Set logging level: DEBUG (detailed info), INFO (operational details),       │
│                                          WARNING (warnings only - default), ERROR (errors only), CRITICAL (critical  │
│                                          only)                                                                       │
│                                          [default: WARNING]                                                          │
│ --quiet           --no-quiet             Suppress console output (only show final file locations)                    │
│                                          [default: no-quiet]                                                         │
│ --version                                                                                                            │
│ --legacy-units                           Use legacy traffic units (KB/sec, MB/sec) instead of default Gbps           │
│ --metrics-source                TEXT     Where sizing peaks come from: live or cloudwatch [default: live]            │
│ --history-days                  INTEGER  Days of CloudWatch history to read (1-90) [default: 14]                     │
│ --replication-group-id          TEXT     ElastiCache replication group for CloudWatch (default: from the host name) │
│ --aws-region                    TEXT     AWS region of the cluster, for CloudWatch                                   │
│ --aws-profile                   TEXT     AWS profile, for CloudWatch                                                 │
│ --sample-interval               FLOAT    Seconds between live INFO samples for peaks [default: 10.0]                 │
│ --tls-ca-file                   TEXT     CA bundle for a server certificate from a private CA                        │
│ --tls-skip-verify                        Do not verify the server certificate (not recommended)                      │
│ --help                                   Show this message and exit.                                                 │
╰──────────────────────────────────────────────────────────────────────────────────────────────────────────────────────╯

```

### Sizing peaks and CloudWatch

Every run records `summary_metric_peak_*` fields next to the window averages. The advisor sizes
on them and states the source in the report:

| Field | Meaning |
|---|---|
| `summary_metric_peak_source` | `live` (INFO samples), or `cloudwatch+live` with `--metrics-source cloudwatch` |
| `summary_metric_peak_memory_gb` | Peak memory of the busiest shard × shard count |
| `summary_metric_peak_ops_sec` | p99 ops/sec of the busiest shard × shard count |
| `summary_metric_peak_engine_cpu_pct` | p99 load on the busiest node's main engine thread, % of one core |
| `summary_metric_peak_network_gbps` | p99 network of the busiest node × shard count |

The busiest shard is treated as typical, so key skew is not averaged away. For live samples the
main-thread load comes from `used_active_time_main_thread` (Valkey 9.1+), else
`used_cpu_*_main_thread`, else whole-process CPU, which errs high; the method used is recorded.

**Node choice.** The advisor's shard calculation compares every current-generation node family
and size in the region (newest generation of each, no data-tiering nodes, burstable nodes only
for development and test), gives each the shard count that covers memory, engine CPU and network,
and ranks them by On-Demand monthly cost with two replicas per shard.

**CPU sizing.** Valkey and Redis OSS run commands on one main thread per node, so a larger node
does not add command capacity per shard; more shards do. With measured engine CPU the advisor
sizes CPU as `engine CPU % × shards ÷ 65%`. Without it, one shard is estimated at about 100K
simple ops/sec (200K on nodes with 4+ vCPUs and enhanced I/O), divided by the command
complexity factor.

**CloudWatch (ElastiCache sources).** Reads hourly maxima of per-minute ElastiCache metrics for
the last `--history-days` days (`EngineCPUUtilization`, `BytesUsedForCache`, `GetTypeCmds`,
`SetTypeCmds`, `NetworkBytesIn`/`Out`, `CurrConnections`) for every node of the replication
group. The group comes from the endpoint name, or from `--replication-group-id`:

```sh
inmemory_assessment --host clustercfg.orders.abc123.use1.cache.amazonaws.com --tls \
  --metrics-source cloudwatch --aws-region us-east-1 --history-days 28
```

CloudWatch and the live samples are used together. The live samples are still taken through
the window, and sizing takes the higher of the two for each metric (`summary_metric_peak_source`
is `cloudwatch+live`, and `summary_metric_peak_sizing_from` says which source set each one). Both
sets are kept as `summary_metric_cloudwatch_peak_*` and `summary_metric_live_peak_*`, and the
console and the advisor's report show them side by side. History catches peaks outside the
window; the live samples catch a spike during it that CloudWatch has not yet published.

It needs AWS credentials allowing `elasticache:DescribeReplicationGroups` (or
`DescribeCacheClusters`) and `cloudwatch:GetMetricData`. If CloudWatch cannot be read, the run
continues on live samples and records why in `summary_metric_peak_fallback_reason`. The connection
to the cluster is always needed: the command inventory and compatibility checks come from `INFO`.

Other observability backends can be added as a `MetricsSource` in `workload_peaks.py`.

### TLS

With `--tls`, the server certificate is verified against the system trust store (ElastiCache
certificates are publicly trusted). When the tool connects to cluster nodes by IP address, it
verifies the certificate chain but not the host name. For a certificate from a private CA, pass
`--tls-ca-file <ca.pem>`. `--tls-skip-verify` turns verification off and prints a warning; use it
only on a network you trust.

## 4. What this tool gathers

The tool connects to each Valkey / Redis OSS node and runs READ-ONLY
commands which collect:

- Server info, memory, persistence, clients, and stats sections
- `CONFIG GET` (if enabled) values for memory and AOF settings
- Loaded modules
- `INFO commandstats` and breakdown of read/write operations
- Key counts per DB and total keys
- Delta over time for memory, commands, and network I/O

### Example Console Output of a 30 second run

```
> inmemory_assessment --host your_cluster_name --duration 30

                          Cluster Summary
┏━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━┳━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━┓
┃ Metric                          ┃ Value                         ┃
┡━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━╇━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━┩
│ Cluster Mode                    │ Enabled                       │
│ Primaries                       │ 2                             │
│ Replicas                        │ 2                             │
│ Engine(s)                       │ Redis OSS 7.2.4               │
│ Total Primary Memory Configured │ 0.81 GB                       │
│ Total Primary Memory Used       │ 0.15 GB                       │
│ Total Primary Keys              │ 84,264                        │
│ Eviction Policy                 │ volatile-lru                  │
└─────────────────────────────────┴───────────────────────────────┘

Cluster workload information
    Client commands       : 2,117.0 / sec
    Avg bytes per command : 1,112 bytes
    Client bandwidth      : 0.019 Gbps
    Replication bandwidth : 0.004 Gbps
    Total bandwidth       : 0.023 Gbps
    Estimated ECPUs/sec   : 2,298

Note: 'Avg bytes per command' represents pure client traffic (replication excluded).

Per-node operation breakdown
    172.31.45.137:6379 (primary): 4 reads/sec, 250 writes/sec, 0.002 Gbps client traffic
    172.31.7.156:6379 (primary): 5 reads/sec, 246 writes/sec, 0.002 Gbps client traffic
    172.31.71.152:6379 (replica): 882 reads/sec, 0.0 writes/sec, 0.008 Gbps client traffic
    172.31.87.128:6379 (replica): 730 reads/sec, 0.0 writes/sec, 0.006 Gbps client traffic


Monitoring Tool Overhead Analysis
    Estimated diagnostic commands : ~72 total
    Estimated diagnostic traffic  : ~2,220 bytes/sec across all nodes
    Per-node diagnostic overhead   : ~0.000004 Gbps average per node
Note: Low-traffic nodes may show mostly diagnostic overhead from this monitoring tool.
JSON report written to: output/output_20251007_231314.json
CSV report written to: output/output_20251007_231314.csv

```

### Mixed workload calculation challenges

For pure workloads (reads-only from replicas, writes-only to primaries), we get accurate metrics.

For mixed workloads on the same nodes, we get reasonable approximations but not perfect precision.

This is because there is no way to assign the total outbound and inbound network traffic to read-or-write related commands.

