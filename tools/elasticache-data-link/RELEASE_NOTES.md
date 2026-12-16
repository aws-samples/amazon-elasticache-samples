# Release notes
## 0.2.43
0.2.42 was built for testing only and not published; its changes are here.
### Check before you upgrade
- **Update the control plane before any link**, so its preflight checks the
  SQL Server capture job. Then update each SQL Server link so its verify task
  checks the job too.
### Fixed
- SQL Server: a stopped or disabled CDC capture job (`cdc.<database>_capture`)
  went unnoticed. Debezium kept polling and writing heartbeats, so a deploy
  reported capture verified while no change reached the cache, and
  `sys.dm_cdc_errors` stayed empty. ECDL now checks the job itself:
  - The deploy preflight blocks a capture job that is stopped, disabled or
    missing, naming the statement that fixes it, and warns on one that runs on
    a schedule instead of continuously. It warns when the link user cannot
    read the job; that needs SELECT on `msdb.dbo.cdc_jobs`,
    `msdb.dbo.sysjobs` and `msdb.dbo.sysjobactivity`.
  - The verify task checks the job on every run (`VerifyIntervalMinutes`,
    default 15). A stopped, disabled or missing job is logged as
    `ERROR verify: ...` with the statement that fixes it, and published as
    `ECDL/Verify` `SourceCaptureJobRunning` 0, for your own alerting. See
    `docs/operations.md`, SQL Server capture job stopped. Changes made while
    the job was stopped are still in the transaction log and reach the cache
    once it runs again.
- The verify task failed on a table keyed by a SQL Server `datetime2`
  ("could not be checked"), and on MySQL a `DATE` or `DATETIME` key could be
  reported as "should be gone" although the row exists. It now reads every
  key type back as the database stores it, and samples tables with
  non-integer keys at several points. A key it cannot read back (float,
  interval, time, Oracle zoned timestamp) is counted in `unchecked_keys`.
- SQL Server: a table keyed by `datetime` or `smalldatetime` could not be
  loaded or verified ("Conversion failed when converting date and/or time from
  character string"). 0.2.41 bound datetime parameters with six fraction
  digits, which SQL Server cannot convert to either type.
## 0.2.41
### Check before you upgrade
- **Update the control plane before any link.** Its deploy role gets two
  read-only permissions, and its preflight checks SQL Server and Oracle.
- **The deploy preflight blocks more**:
  - SQL Server: CDC off on the database or a table, a missing signalling
    table, SQL Server Agent stopped, Express or Web edition, a table or
    schema typed in another case.
  - Oracle: not ARCHIVELOG, no minimal supplemental logging, a CDB, a table
    without (ALL) COLUMNS logging or without a primary key, a missing
    signalling table.
  - PostgreSQL: a transform that reads a generated column; a filtered table
    with TOAST-able columns unless it is REPLICA IDENTITY FULL; a streaming
    table without a primary key.
  - MySQL and PostgreSQL: a table typed in another case than the database
    stores it.
### Fixed
- Changing `advanced.sink` `min_count` or `max_count` on a running link
  failed the update and its rollback: the deploy role could not read the
  scalable target's scheduled actions and tags.
- Oracle links work with lower-case names in the link file: table names,
  filters, columns, renames and denormalize fields are matched in upper case.
- Values the loader writes now match the text CDC writes for the same row:
  - MySQL FLOAT, BOOLEAN, REAL, numbers inside JSON, and spatial columns.
  - SQL Server datetime2, time and datetimeoffset with more than 3 fraction
    digits (keys of these types no longer duplicate rows), and alias types.
  - PostgreSQL float, numeric, uuid, bytea and enum arrays, and numeric
    NaN/Infinity.
  - Oracle TIMESTAMP WITH (LOCAL) TIME ZONE and INTERVAL.
- PostgreSQL generated columns are left out of the cache: CDC never sends
  them, so the first update removed the loaded value.
- A table keyed by a non-integer number (Oracle NUMBER without scale,
  DECIMAL, float) loads every row; a key such as 2.5 was skipped.
- Oracle keeps every archive log the database retains by default
  (`log.mining.archive.log.hours=0`), so a pause over 24 hours can resume.
- `ecdl signal ddl` prints the INSERT grant for an Oracle signalling table in
  another schema.
### Docs
- `docs/benchmark-mysql-vs-ecdl.md`: MySQL vs MySQL + ECDL + ElastiCache on an
  object workload, with cost at the same read capacity.
- SQL Server schema changes (capture instances) and that a CDC table cannot be
  truncated.
## 0.2.40
### Fixed
- The SQL Server keep-alive and the PostgreSQL slot check pass host, port,
  database and TLS settings to the JDBC driver as connection properties. They
  were joined into the URL, where a `;` or `?` in a name could add a setting.
- YAML is read with `yaml.safe_load` only. The link-file parser behind the UI
  still refuses aliases and `!` tags; the CLI still accepts aliases.
- The release a template pins is read without a backtracking regular
  expression.
## 0.2.39
### Check before you upgrade
- **The pages superseded by links are gone**: Data Sources, Connectors,
  Brokers, Targets, Pipelines, Pipeline Deployments, the old Monitor and the
  Randomizer, with their API (`/api/sources`, `/api/connectors`,
  `/api/brokers`, `/api/targets`, `/api/pipelines`, `/api/deployments`,
  `/api/randomizer`). Links replace them. Their records stay in the control
  plane's database; a backup still includes them.
### Changed
- CI runs the integration suites against real Valkey servers (a primary with a
  replica, a cluster) and the Debezium broker writer's unit and integration
  tests, which used to be skipped or run only by hand.
## 0.2.38
Supersedes 0.2.37, whose loader stopped on a uuid or uniqueidentifier key.
### Fixed
- The load of a table keyed by a PostgreSQL uuid or a SQL Server
  uniqueidentifier stopped at once: neither type has MIN/MAX. The key range
  is now read from the ends of the index.
## 0.2.37
### Check before you upgrade
- **Update the control plane before any link**, as for 0.2.29.
- **The deploy preflight blocks more**: a MySQL user without `REPLICATION
  SLAVE`/`REPLICATION CLIENT` or a source with `binlog_row_value_options=
  PARTIAL_JSON`; a PostgreSQL user without replication, a publication that does
  not publish updates or deletes, and a partitioned table whose publication
  does not publish via the partition root. Each finding prints the fix.
- An update with an older release than a stack runs is refused; use
  `--allow-downgrade` to go back on purpose.
### Fixed
- Tables whose key is not an integer (uuid, text, date) can be loaded. The
  load stopped with `FATAL: ... split into integer ranges`.
- One deploy of a link at a time, whether from the CLI or the control plane
  (a lock in the link's broker that expires 2 minutes after its holder stops).
- Every insert and update replaces the cached row, so a column renamed or
  dropped at the source no longer leaves its old field in the cache.
- Partitioned PostgreSQL tables are listed; the preflight said they did not
  exist.
## 0.2.36
### Check before you upgrade
- **Update the control plane before any link**, as for 0.2.29.
- **MySQL tables with `BIGINT UNSIGNED` values of 2^63 or more**: reload them;
  their values and keys were negative and are now exact.
- A link whose source ARN is a read replica or an Aurora instance is refused at
  the next apply; point it at the primary or the cluster ARN.
### Fixed
- MySQL `BIGINT UNSIGNED` is cached exactly. 18446744073709551615 was cached
  as `-1`, by the loader and by CDC.
- A read replica's ARN, or an Aurora instance's ARN, is refused as a source
  with the ARN to use instead. Capture failed on a replica, and stayed on an
  Aurora instance after a failover made it a reader.
## 0.2.35
Observability: a regular check of the cache against the source, loss the
monitor could not see, and the sources' own capture health.
### Check before you upgrade
- **Update the control plane before any link**, as for 0.2.29. Then apply each
  link once, so its loader stack gets the check's task definition.
### Added
- **The cache is checked against the source** every 15 minutes, read only, for
  links that load and then stream. It samples about 150 rows per table from
  random primary keys and about 50 cache keys, works out what the cache should
  hold with the loader's own rules (a row the filter drops must be absent),
  and reports only rows still wrong 5 and 30 seconds later. Metrics
  `ECDL/Verify` `RowsMissing`, `RowsDifferent`, `RowsExtra`; see
  docs/operations.md, Checking the cache against the source. About $1 a month
  per link.
- The same run reports PostgreSQL replication-slot lag and `wal_status`
  (`SourceSlotLagBytes`) and the age of the SQL Server capture job's newest
  change (`SourceCaptureAgeSeconds`), with an ERROR line when the slot is
  about to be or was invalidated, or the capture job is stopped.
### Fixed
- The Pipeline Monitor's integrity verdict said "no loss" while the sink
  counted evicted target keys, vanished entries or dropped dead letters. Those,
  and the cache check's findings, now make it `loss`.
- Debezium refuses to start on a PostgreSQL slot that was invalidated
  (`wal_status` lost); it was listed, so it looked present.
- A stopping sink task publishes its last interval of counters.
## 0.2.34
Fixes the review findings that let the cache hold wrong data with no error,
and verifies TLS from Debezium to the source.
### Check before you upgrade
- **Update the control plane before any link**, as for 0.2.29.
- **External sources without a CA-signed certificate need `source.tls: false`.**
  Debezium now verifies the source certificate and host name. A server with
  a self-signed certificate, or one reached by IP address, fails with a
  certificate error until its link sets `tls: false` (now accepted).
- **SQL Server and Oracle links: run `ecdl signal ddl <link>.yaml` again**
  for the new signalling collection name. The table is the same.
- **Composite primary keys whose values contain `:` or `\`**: reload those
  tables and delete their old keys; the key format of such rows changed.
### Fixed
- Two links whose cache keys nest (table `shop`, and another link with
  `key_prefix: shop`) are refused like links with equal keys. A reload of
  one deleted the other's rows.
- A change without the column a filter reads (the column was renamed or
  dropped, or an unchanged TOAST/LOB value) is dead-lettered with reason
  `filter-field-missing`, replayable after the filter is fixed. It used to
  delete the row from the cache.
- MySQL: a table in another database (`Sales.orders`) is captured. It was
  loaded and then never updated.
- SQL Server and Oracle: signals name `database.schema.table`, as Debezium
  3.0 needs. Every signal was ignored, so an added table or a changed
  transform was never back-filled.
- A composite key with `:` in a value no longer shares a cache key with
  another row.
- Debezium verifies TLS to the source: MySQL `verify_identity`, PostgreSQL
  `verify-full`, SQL Server encrypted with a truststore (it was plaintext).
- A redeploy after a failed update quoted the old update's failure.
## 0.2.33
- A failed deploy quoted the entrypoint's start-up lines (JVM heap, source
  engine) as if they were the cause. It now quotes only error lines, and the
  missing `source.secret_json_key` message names the fix on its first line.
## 0.2.32
Fixes three defects found in end-to-end tests of SQL Server 2022 on EC2 and
Aurora PostgreSQL 16.
### Check before you upgrade
- **Update the control plane before any link**, as for 0.2.29.
- **SQL Server links: run `ecdl signal ddl <link>.yaml` again** and apply the
  `GRANT INSERT, DELETE` it prints (not needed for `sa` or `db_owner`).
### Fixed
- SQL Server: a link deployed on a source with no writes since CDC was
  enabled failed every poll with error 313 and never streamed. Debezium now
  writes and deletes one row in the link's signalling table 20 seconds after
  it starts and then every 5 minutes, so the capture job always has a recent
  transaction. A failed write is one WARN and never stops capture.
- Secrets: a secret tagged `ecdl:link` was denied to link tasks as soon as
  `PipelineSecretArns` held any ARN, and the task failed with
  `ResourceInitializationError`. The tag is now honoured either way.
- Deploy errors: a stack failure or a capture that never streams now quotes
  why ECS stopped the task and the task log's last ERROR, FATAL and `ECDL:`
  lines, instead of only "ECS Deployment Circuit Breaker was triggered" or
  "no heartbeat".
## 0.2.31
Fixes the known vulnerabilities in the images and their dependencies.
(0.2.30 was published with the same changes except the Alpine Python
images, and is superseded; do not deploy it.)
### Check before you upgrade
- **Update the control plane before any link**, as for 0.2.29.
- **Debezium runs on a different base image.** The image keeps upstream's
  Debezium Server 3.0.6 files unchanged but runs them on the current Eclipse
  Temurin 21 JRE (Ubuntu) instead of upstream's Red Hat UBI 8 with Java 21.0.5.
  It runs as the same uid (185). Nothing in a link changes.
- **The UI is built with Vite.** Create React App is unmaintained and pinned
  build tools with known vulnerabilities. The served files and their paths
  are the same. Developers: `npm ci`, then `npx vitest run` and
  `npx vite build` in `frontend/` (Node 22).
### Fixed
- `npm audit`: 0 vulnerabilities (was 54: 3 critical, 31 high). axios 1.21.1.
- Image OS packages: every image applies the OS fixes published since its base
  image at build time, and `release.sh push` builds without a layer cache so
  each push takes that day's fixes. The sink builds with Go 1.27 on Alpine
  3.24.
- The API and the loader run on Python's Alpine 3.24 images. Debian 13's glibc
  had findings Debian does not plan to fix.
- cfn-guard: the control-plane instance has detailed (one-minute) monitoring,
  about $2 a month.
- checkov (Dockerfiles): every image has a `HEALTHCHECK`.

## 0.2.29
Fixes the Medium and Low findings of a code review (Jira stories F009-F198; code comments name the story each change belongs to).
### Check before you upgrade
- **Update the control plane before any link.** A link update now creates a
  small Lambda function that restarts the tasks when a secret changes; the
  control plane's deploy role is what allows that. In load-balancer mode,
  `UiHostNames` is still required (0.2.26).
- **The loader verifies TLS to the source.** It connects with certificate and
  host-name checks (PostgreSQL `verify-full`) against the Amazon RDS CA
  bundle and the system CAs. A source with a private or self-signed
  certificate fails the load; set `source.tls: false` for an external source
  that cannot present a verifiable certificate.
- **Data Sources need a secret ARN.** The older Data Sources page no longer
  stores passwords. Each source must name a Secrets Manager secret
  (`password_secret_arn`); a stored password is blanked on start and a source
  without a secret cannot connect.
- **JSON secrets that are not RDS-managed need `source.secret_json_key`.**
  Without it such a secret is sent whole as the password and the login fails.
- **Settings that never took effect are now refused.** Every setting the
  link schema accepts now reaches a stack, or validation refuses it and says
  why (for example `advanced.sink.cpu`, `debezium.max_queue_size`,
  `broker.engine_version`). Remove them from link files before the next apply.
- **Names with `$` are refused**, along with any character outside letters,
  digits, `_` and `-` in table, schema and database names. Debezium renamed
  their streams, so they never worked.
- **`snapshot_mode: initial` with `mode: initial_load_and_cdc` is refused.**
  Both the loader and Debezium loaded every table. Use `mode: cdc`.
- **Expressions use one grammar for both engines.** A filter or computed
  column that one engine used to accept and the other refused is now refused
  on both.
### Behaviour changes
- **New links get a larger broker:** `cache.m7g.large` with three nodes (about
  $345 a month in us-east-2, was about $46). Running brokers keep their size;
  set `advanced.broker.node_type` and `replicas` to choose.
- **Tables with no key are blocked** at deploy for `cdc` and
  `initial_load_and_cdc` links. Every change of such a table was a dead
  letter.
- **Deleting a link refuses while the broker holds changes** not yet in the
  cache, or dead letters. The UI shows what is at risk and asks for a
  checkbox; the CLI needs `--delete-backlog` with `--yes`; the API needs
  `"delete_backlog": true`. A delete also refuses while a stack is updating,
  and stops running loader tasks first. The teardown keeps the last error
  lines of each log group in its result.
- **A key clash with another deployed link is refused** even with
  `ignore_preflight`. Set `advanced.key_prefix` or use another cache.
- **A new secret value restarts the tasks that use it**: a new source secret
  restarts Debezium, a new target secret restarts the sink. This includes a
  value changed by hand. For a target credential, add the new one beside the
  old, update the secret, wait for the sink, then remove the old one
  ([operations](docs/operations.md)).
- **Port 5000 is closed in cidr mode.** The UI calls the API through
  `:3000/api`; scripts should use `http://<ip>:3000/api/`. The SSM tunnel is
  unchanged (`ecdl-ui --api-port 5000` still forwards the API).
- **MySQL capture takes no table lock** when it reads no data (the default):
  `snapshot.locking.mode=none`. The documented grants are now complete.
  `SnapshotMode` defaults to `no_data`; `recovery` rebuilds the schema
  history without a reload (not PostgreSQL).
- **PostgreSQL slots move while tables are idle** (heartbeat action query),
  so WAL no longer accumulates on the source.
- **Debezium gets 75% of the task memory for its heap** and exits on
  `OutOfMemoryError`, so ECS restarts it.
- **The Randomizer API is off** unless the API runs with
  `ECDL_ENABLE_RANDOMIZER=true`; the page is hidden.
- **The monitor shows no source row values** without the
  `MonitorSourceSecretArns` opt-in, and sends the `DEMO_*` passwords only when
  no link is watched. Cached secrets expire after 5 minutes.
- **New alarms:** sink silent, new dead letters, dead letters dropped at
  `DLQ_MAX_LEN`, capture paused for longer than planned, the third broker
  node's replication lag and failover. A planned pause no longer counts as
  capture down. The wizard has an alarm email field, and the monitor warns
  when alarms reach nobody.
- **The UI shows a paused pipeline as paused**, and a rolled-back update as
  failed.
- **A failed load names its last error** and its log stream.
- **Images and dependencies are pinned** by digest and hash; the API runs as
  a non-root user. `release.sh push` refuses a dirty tree and repositories
  with MUTABLE tags, and writes `infra/images.lock`.
- **Each control-plane release is gated**: the update waits for the new API
  to report healthy, and rolls back if it does not.

## 0.2.26

### Check before you upgrade

- **MySQL sources must have GTIDs on.** Check `gtid-mode` and
  `enforce_gtid_consistency` in the source's parameter group (Aurora: the
  cluster parameter group); both must be `ON`. Without GTIDs, after a writer
  change (failover, blue/green switchover, restore) Debezium resumes at a binlog
  position that only meant something on the old writer, and can skip changes.
  The deploy preflight now blocks a MySQL source with GTIDs off. Turn them on
  before your next deploy: it is a parameter group change and a reboot. An RDS
  instance with read replicas needs the stepped procedure in
  [Enabling GTID-based replication](https://docs.aws.amazon.com/AmazonRDS/latest/UserGuide/mysql-replication-gtid.configuring-existing-read-replicas.html).
  See [prerequisites](docs/prerequisites.md). `ignore_preflight` deploys anyway;
  use it only if you accept that risk.
- **Pipeline tasks read only the secrets you allow.** With `PipelineSecretArns`
  empty, tasks could read any secret in the account. They now read ECDL's own
  secrets, the secrets listed in `PipelineSecretArns`, and secrets tagged
  `ecdl:link`. Before you update the control plane, tag each link's source and
  target secret `ecdl:link`, or list them in `PipelineSecretArns`. Otherwise
  Debezium and the sink fail the next time ECS starts them. The deploy
  preflight warns about a secret that is neither.
- **Load-balancer mode needs `UiHostNames`.** The API now refuses requests whose
  Host header is not on its list, in every mode. In load-balancer mode, set
  `UiHostNames` to the host names users open; the stack refuses to update
  without it.
- **The control plane is created from S3.** Its template is larger than the
  51,200 bytes CloudFormation accepts inline. `./release.sh push` uploads it to
  your template bucket; create and update the stack with `--template-url`.

### Behaviour changes

- Deleting a link keeps a final snapshot of its broker. The teardown output
  names it and prints the command to delete it.
- The sink confirms each batch reached a target replica (`WAIT`) before it
  acknowledges it. Measured locally: about 25-30% fewer writes per second on a
  single-shard target with a replica, no measurable change on a cluster. A
  target user needs the `WAIT` command; `TARGET_WAIT_REPLICAS=0` turns it off.
- A `TRUNCATE` on the source now empties the table in the cache. PostgreSQL
  publications must publish `truncate` (they do unless created with a
  `publish` list that leaves it out).
- PostgreSQL links get their own publication, `ecdl_<link>_pub`. Running links
  keep the one they use.
- Debezium refuses to start when the broker has lost a link's stored position,
  instead of silently starting from the current position. See
  [operations](docs/operations.md#debezium-refuses-to-start-no-stored-offset).
- The background probe that wrote to a customer row is off by default.
