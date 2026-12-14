# Benchmark: MySQL vs MySQL + ECDL + ElastiCache

**Dates:** December 3 and 7, 2026 · **Region:** us-east-2 · **Prices:** on-demand, us-east-2

## Summary

ECDL keeps a denormalized copy of each business object (order + customer + product) in ElastiCache, kept fresh from MySQL by change data capture. The application reads the whole object with one `HGETALL` instead of a 3-table JOIN.

### Same read capacity (~290K object reads/s, 99% reads)

| | MySQL (writer + 3 readers) | MySQL + ECDL + cache (2 shards) |
|---|---|---|
| Object reads/s | 280,564 | 291,740 |
| Read p99 latency | 5.71 ms | 2.23 ms (2.6× lower) |
| Database instances | 4 | 1 |
| Cost per hour | $7.68 | $4.23 (45% lower) |
| Cost per million reads | $0.0076 | $0.0040 (47% lower) |
| Cache freshness, p99 | n/a | 182 ms |

### Same read capacity (~155K object reads/s, 99% reads)

| | MySQL (writer + 2 readers) | MySQL + ECDL + cache |
|---|---|---|
| Object reads/s | 157,735 | 154,001 |
| Read p99 latency | 0.97 ms | 1.0 ms |
| Database instances | 3 | 1 |
| Cost per hour | $5.76 | $3.13 (46% lower) |
| Cost per million reads | $0.0101 | $0.0056 (44% lower) |

### Same database (one Aurora writer)

| | MySQL alone | MySQL + ECDL + cache |
|---|---|---|
| Object reads/s (99% reads) | 59,419 | 154,001 (2.6×) |
| Read p99 latency (99% reads) | 10.8 ms | 1.0 ms (10× lower) |
| Object reads/s (95% reads) | 51,503 | 107,018 (2.1×) |
| Simple key lookups, peak (100% reads) | 120,915 | 309,245 (2.6×) |
| Cache freshness, p99 (MySQL commit → visible in cache) | n/a | 97–402 ms |
| Cache correctness (sampled objects vs MySQL) | n/a | 0 differences |

All rows are at 64 clients except the simple key peak (256 clients).

### ECDL scales out

| ECDL size | $/h (incl. MySQL writer) | Object reads/s (99% reads) | Read p99 | Freshness p99 |
|---|---|---|---|---|
| 1 cache shard, 4 sink tasks | 3.13 | 154,001 | 1.0 ms | 221 ms |
| 2 cache shards, 8 sink tasks | 4.23 | 291,740 | 2.23 ms | 182 ms |

Doubling the cache shards gave 1.9× the reads with the same freshness, for $1.10/h more. Adding one Aurora reader adds $1.92/h.

## Resources

### MySQL alone

| Component | Size | vCPU / memory | $/h |
|---|---|---|---|
| Aurora MySQL 8.0 (3.08.0) writer | Serverless v2, pinned at 16 ACU (min = max) | 16 ACU ≈ 32 GiB memory, with matching CPU¹ | 1.92 |
| **Total** | | | **1.92** |

### MySQL + ECDL + cache

| Component | Size | vCPU / memory | $/h |
|---|---|---|---|
| Aurora MySQL writer (same as above) | Serverless v2, 16 ACU | ≈ 32 GiB | 1.92 |
| ElastiCache for Valkey 9.0 (the cache the app reads) | 2× cache.r6g.xlarge (1 shard, primary + replica) | 4 vCPU, 26.32 GiB each | 0.66 |
| ECDL broker, ElastiCache for Valkey 9.0 | 2× cache.m7g.large | 2 vCPU, 6.38 GiB each | 0.25 |
| ECDL capture (Debezium), Fargate | 1 task | 2 vCPU, 4 GB | 0.10 |
| ECDL sink, Fargate | 4 tasks (autoscaling 4–8) | 1 vCPU, 2 GB each | 0.20 |
| **Total** | | | **3.13** |

### MySQL + ECDL + cache, scaled out (December 7)

| Component | Size | vCPU / memory | $/h |
|---|---|---|---|
| Aurora MySQL writer (same as above) | Serverless v2, 16 ACU | ≈ 32 GiB | 1.92 |
| ElastiCache for Valkey 9.0 (the cache the app reads) | 4× cache.r6g.xlarge (2 shards, primary + replica each) | 4 vCPU, 26.32 GiB each | 1.32 |
| ECDL broker, ElastiCache for Valkey 9.0 | 2× cache.m7g.xlarge | 4 vCPU, 12.93 GiB each | 0.50 |
| ECDL capture (Debezium), Fargate | 1 task | 2 vCPU, 4 GB | 0.10 |
| ECDL sink, Fargate | 8 tasks | 1 vCPU, 2 GB each | 0.39 |
| **Total** | | | **4.23** |

¹ AWS sizes an ACU as about 2 GiB of memory with corresponding CPU and networking; it doesn't publish a vCPU count per ACU.

### Load generator (same for both, not in the cost)

| Component | Size | vCPU / memory |
|---|---|---|
| EC2 client | 1× c6a.8xlarge, same AZ as the database | 32 vCPU, 64 GiB |

The client's CPU peaked at 54%, so the client was not the bottleneck.

### Data

| Table | Rows |
|---|---|
| bench_o (orders) | 5,000,000 |
| bench_c (customers) | 1,000,000 |
| bench_p (products) | 100,000 |

## Method

- **Workload:** each read fetches one order with its customer and product.
  - MySQL: a 3-table JOIN by primary key.
  - ECDL: one `HGETALL bj:bench_o:<id>` on a hash that ECDL keeps denormalized with `cust_*` and `prod_*` fields.
- **Writes:** always `UPDATE` on MySQL in both setups. ECDL carries each change to the cache; the application never writes to the cache.
- **Mix:** 99% and 95% reads. Keys are uniform over all 5M orders.
- **Concurrency:** 16, 64, 256, 512, 1,024 and 2,048 closed-loop clients. Each step has a 20 s warm-up and 60 s measured.
- **Freshness probe:** commit a new value in MySQL, then poll the cache until it appears.
- **Validity:** a step with more than 0.1% errors is invalid. No step was invalid.
- **Connections:** MySQL used TLS with the RDS CA. Aurora `max_connections` was raised to 3,000 so the database was never connection-limited. Cache reads used both the primary and the replica.

## Results: object reads, by concurrency

### 99% reads

| Clients | MySQL ops/s | MySQL p99 | ECDL ops/s | ECDL p99 | ECDL freshness p50 / p99 |
|---|---|---|---|---|---|
| 16 | 48,984 | 0.70 ms | 58,102 | 0.55 ms | 16 / 31 ms |
| 64 | 59,419 | 10.8 ms | 150,762 | 1.12 ms | 26 / 97 ms |
| 256 | 54,023 | 19.5 ms | 168,679 | 3.59 ms | 1.1 / 3.1 s ² |
| 512 | 52,789 | 28.1 ms | 177,266 | 6.73 ms | > 13 s ² |
| 1,024 | 52,025 | 43.4 ms | 177,787 | 12.5 ms | > 30 s ² |
| 2,048 | 50,194 | 74.5 ms | 173,228 | 25.5 ms | > 30 s ² |

### 95% reads

| Clients | MySQL ops/s | MySQL p99 | ECDL ops/s | ECDL p99 | ECDL freshness p50 / p99 |
|---|---|---|---|---|---|
| 16 | 35,423 | 0.66 ms | 39,061 | 0.61 ms | 28 / 131 ms |
| 64 | 51,503 | 5.73 ms | 107,018 | 0.96 ms | 118 / 402 ms |
| 256 | 47,612 | 20.7 ms | 171,430 | 3.12 ms | > 30 s ² |
| 512 | 46,807 | 28.5 ms | 184,118 | 6.16 ms | > 30 s ² |
| 1,024 | 45,179 | 45.1 ms | 185,593 | 11.9 ms | > 30 s ² |
| 2,048 | 43,453 | 77.7 ms | 179,850 | 25.6 ms | > 30 s ² |

### Scaled-out ECDL (2 cache shards, 8 sink tasks)

| Clients | 99% reads ops/s | p99 | Freshness p50 / p99 | 95% reads ops/s | p99 | Freshness p50 / p99 |
|---|---|---|---|---|---|---|
| 64 | 122,523 | 1.08 ms | 21 / 38 ms | 92,693 | 1.05 ms | 28 / 202 ms |
| 128 | 206,831 | 1.48 ms | 23 / 39 ms | 155,382 | 1.36 ms | 87 / 511 ms |
| 256 | 291,740 | 2.23 ms | 26 / 182 ms | 227,118 | 2.14 ms | 2.8 / 11.7 s ² |
| 512 | 303,198 | 5.58 ms | 0.3 / 1.7 s ² | 290,565 | 4.47 ms | > 30 s ² |
| 1,024 | 323,409 | 11.8 ms | > 18 s ² | 318,681 | 9.16 ms | > 30 s ² |

² At this load the cache nodes were at 90–100% engine CPU, so changes reached the cache late. Adding cache shards moves this point up (see the scaled-out table).

MySQL peaks at 64 clients and gets slower as more clients are added. The cache keeps serving more reads up to about 178K–186K ops/s.

## Results: simple key lookups (one row by primary key)

| Clients | MySQL ops/s | MySQL p99 | ECDL ops/s | ECDL p99 |
|---|---|---|---|---|
| 16 | 74,011 | 0.35 ms | 60,704 | 0.54 ms |
| 64 | 120,915 | 1.52 ms | 178,234 | 1.09 ms |
| 256 | 115,221 | 13.7 ms | 309,245 | 1.75 ms |
| 512 | 106,835 | 19.4 ms | 297,715 | 3.92 ms |
| 1,024 | 102,422 | 29.1 ms | 280,569 | 8.38 ms |
| 2,048 | 100,902 | 44.4 ms | 226,858 | 20.1 ms |

At 95% reads, peak throughput was 72,881 for MySQL vs 211,146 for ECDL (2.9×) with uniform keys, and 71,077 vs 225,591 (3.2×) with Zipf keys. Freshness p99 stayed under 600 ms at every step. This test ran with 2 sink tasks; the MySQL + ECDL setup cost $3.03/h.

## Cost to reach the same read capacity

At 99% reads (64 clients for the ~155K rows, 256 clients for the ~290K rows):

| Setup | $/h | Object reads/s | p99 |
|---|---|---|---|
| MySQL writer + 2 Aurora readers | 5.76 | 157,735 | 0.97 ms |
| MySQL + ECDL + cache | 3.13 | 154,001 | 1.0 ms |
| MySQL writer + 3 Aurora readers | 7.68 | 280,564 | 5.71 ms |
| MySQL + ECDL + cache, 2 cache shards | 4.23 | 291,740 | 2.23 ms |

Each reader is the same size as the writer: Serverless v2, 16 ACU, $1.92/h.

## Scaling

Each ECDL component scales out independently: cache shards and replicas, sink tasks (autoscaling between a minimum and maximum), and broker node size. Going from 1 to 2 cache shards (and 4 to 8 sink tasks) took the reads ECDL served with sub-200 ms freshness from 154K to 292K per second (1.9×).

## Not measured

- Aurora replica lag on the MySQL + readers setup.
- More than 2 cache shards.
- Reserved-instance or Savings Plans pricing.
