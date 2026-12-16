"""List the tables and columns in a source, so they can be picked not typed.

This is the ONLY place in the control plane that reads a secret VALUE. Everything
else -- resolution, planning, discovery -- uses only describe calls, deliberately,
because a control plane that never holds a credential cannot leak one. Listing a
database's tables genuinely cannot be done that way: there is no AWS API for "what
is inside this database", so it takes a connection, and a connection takes the
password.

The rules that follow from that, all enforced below:

* The value is read, used for one catalogue query, and dropped. It is never
  returned, never logged, never stored, and never put in a config dict.
* Driver error text is scrubbed before it leaves this module. A connection failure
  from some drivers echoes the parameters it was given, and this is the one code
  path where those parameters include a password.
* Failure is a RESULT, not an exception. The control plane usually cannot reach a
  customer's database -- different VPC, no security group rule -- and that is an
  ordinary situation with a clear fallback: type the table names. So every
  failure comes back as `listed: false` with a reason and that fallback stated,
  rather than as an error that makes the form look broken.

Engine support differs by engine, and this module reports that accurately:
    MySQL / Aurora MySQL   pymysql        in backend/requirements.txt
    PostgreSQL / Aurora PG psycopg2       in backend/requirements.txt
    SQL Server             pymssql        in backend/requirements.txt
    Oracle                 oracledb       in backend/requirements.txt (thin mode)
Adding a driver is a one-line requirements change, but claiming support we have
not got would turn a clear "type the names" into a stack trace.
"""

import json

from .resolve import (
    ENGINE_FACTS,
    Clients,
    ResolutionError,
    describe_external_source,
    describe_source,
    engine_family,
)

# Short on purpose. The common failure is no network path, which manifests as a
# hang, and a form that appears frozen for thirty seconds reads as broken. Eight
# seconds is long enough for a working in-VPC connection and short enough that a
# blocked one answers while someone is still looking at the screen.
CONNECT_TIMEOUT_SEC = 8

# Catalogue queries are cheap, but a source under load can still make one wait,
# and this runs inside a web request.
QUERY_TIMEOUT_SEC = 15

# Drivers per engine family. Absence is a supported outcome, not a bug.
_DRIVERS = {
    'mysql': ('pymysql', 'pymysql'),
    'postgresql': ('psycopg2', 'psycopg2-binary'),
    'sqlserver': ('pymssql', 'pymssql'),
    'oracle': ('oracledb', 'oracledb'),
}


def _import_driver(family):
    """The driver module for an engine, or None plus how to get it."""
    module_name, package = _DRIVERS[family]
    try:
        return __import__(module_name), None
    except ImportError:
        return None, package


def _scrub(text, password):
    """Remove a password from text before it is shown to anyone.

    An extra safeguard. Most drivers do not echo credentials, but this is the only
    module holding one, so this is the one place the safeguard is needed.
    """
    out = str(text)
    if password:
        out = out.replace(password, '********')
    return out


def read_credential(clients, secret_arn, json_key=None):
    """Username and password from a secret, accepting both shapes in use.

    RDS-managed secrets hold JSON with `username` and `password`. Manually created ones
    are often just the password as plaintext. The Go sink and the bulk loader make
    the same distinction the same way, on purpose: a credential that worked for
    one component and not another would be a half-failure, which is harder to
    diagnose than a clean one.
    """
    try:
        response = clients.secretsmanager.get_secret_value(SecretId=secret_arn)
    except Exception as exc:  # noqa: BLE001
        name = type(exc).__name__
        text = str(exc)
        if 'AccessDenied' in name or 'AccessDenied' in text or 'not authorized' in text:
            raise ResolutionError(
                'not permitted to read the credential {}'.format(secret_arn),
                'Listing tables needs GetSecretValue on that secret. Without it '
                'you can still deploy -- enter the table names manually.')
        if 'ResourceNotFound' in name or 'ResourceNotFound' in text:
            raise ResolutionError(
                'the credential {} does not exist'.format(secret_arn))
        raise ResolutionError(
            'could not read the credential {}: {}'.format(secret_arn, text))

    raw = response.get('SecretString')
    if raw is None:
        # A binary secret cannot be a database password in any shape we support.
        raise ResolutionError(
            'the credential {} holds binary data, not a password'.format(
                secret_arn))

    raw = raw.strip()
    if raw.startswith('{'):
        try:
            document = json.loads(raw)
        except ValueError:
            # Looked like JSON and is not. Treating it as a plaintext password
            # that happens to start with a brace is the safer reading -- the same
            # judgement the Go sink makes about auth tokens.
            return None, raw
        if isinstance(document, dict):
            password = document.get(json_key or 'password')
            if not password:
                raise ResolutionError(
                    'the credential {} is JSON with no "password" field'.format(
                        secret_arn),
                    'A database credential must hold the password, either as '
                    'JSON with username and password or as plain text.')
            return document.get('username'), password
    return None, raw


def _connect(family, driver, host, port, user, password, database, tls=True):
    """Open a connection, or raise the driver's own error for classification.

    Over verified TLS: the source is an RDS endpoint, whose certificate must
    chain to the RDS CA bundle and name the host (sourcetls)."""
    from .sourcetls import mysql_tls, postgresql_tls
    # SQL Server and Oracle connect the way the bulk loader does, so the check
    # sees what the pipeline will see.
    if family == 'sqlserver':
        return driver.connect(
            server=host, port=str(port or 1433), user=user, password=password,
            database=database or 'master', login_timeout=CONNECT_TIMEOUT_SEC,
            timeout=QUERY_TIMEOUT_SEC, autocommit=True,
            # Encrypted unless the link says the source has no TLS.
            encryption='require' if tls else None)
    if family == 'oracle':
        connection = driver.connect(
            user=user, password=password, host=host, port=int(port or 1521),
            service_name=database, tcp_connect_timeout=CONNECT_TIMEOUT_SEC)
        connection.call_timeout = QUERY_TIMEOUT_SEC * 1000
        return connection
    if family == 'mysql':
        return driver.connect(
            host=host, port=int(port or 3306), user=user, password=password,
            database=database or None, connect_timeout=CONNECT_TIMEOUT_SEC,
            read_timeout=QUERY_TIMEOUT_SEC, write_timeout=QUERY_TIMEOUT_SEC,
            # No autocommit needed: everything here is a read.
            charset='utf8mb4', **mysql_tls())
    if family == 'postgresql':
        return driver.connect(
            host=host, port=int(port or 5432), user=user, password=password,
            dbname=database, connect_timeout=CONNECT_TIMEOUT_SEC,
            # Stops a catalogue query from outliving the web request.
            options='-c statement_timeout={}s'.format(QUERY_TIMEOUT_SEC),
            **postgresql_tls())
    raise ResolutionError(
        'listing tables is not implemented for {}'.format(
            ENGINE_FACTS[family]['label']))


def _classify(family, exc, host, port, user, password):
    """Turn a driver error into something with a fix in it.

    Each of these was chosen because the raw driver message does not say what to
    do. "timed out" in particular is the single most likely outcome when the
    control plane is in a different VPC from the database, and on its own it
    reads like the database is down.
    """
    text = _scrub(exc, password)
    lowered = text.lower()
    label = ENGINE_FACTS[family]['label']

    if 'timed out' in lowered or 'timeout' in lowered or "can't connect" in lowered \
            or 'could not connect' in lowered or 'connection refused' in lowered \
            or 'cannot connect' in lowered or 'unable to connect' in lowered \
            or 'dpy-6005' in lowered:
        return {
            'stage': 'connect',
            'error': 'could not reach {} at {}:{} within {}s'.format(
                label, host, port, CONNECT_TIMEOUT_SEC),
            'hint': 'The control plane needs a network path to the database: the '
                    'same VPC (or a peered one) and a security group rule '
                    'allowing it in on that port. This does not block '
                    'deployment -- the pipeline tasks run inside your VPC and '
                    'reach it directly. Enter the table names manually instead.',
            'detail': text,
        }
    if 'certificate' in lowered:
        return {
            'stage': 'connect',
            'error': 'the TLS certificate of {} at {}:{} could not be verified'.format(
                label, host, port),
            'hint': 'The control plane verifies the source certificate against the '
                    'Amazon RDS CA bundle and the endpoint name. Connect to the '
                    'RDS endpoint itself, not an alias or IP address. Enter the table '
                    'names manually instead.',
            'detail': text,
        }
    if 'access denied' in lowered or 'password authentication failed' in lowered \
            or 'authentication failed' in lowered or 'login failed' in lowered \
            or 'ora-01017' in lowered:
        return {
            'stage': 'authenticate',
            'error': '{} rejected the credential for user {!r}'.format(label, user),
            'hint': 'Check that the secret holds this database\'s password. The '
                    'username came from the cluster\'s RDS admin user; a secret for a '
                    'different user needs its own "username" field.',
            'detail': text,
        }
    if 'unknown database' in lowered or 'does not exist' in lowered:
        return {
            'stage': 'connect',
            'error': 'the database named in the link does not exist on this server',
            'hint': 'Check source.database. RDS reports no default database name '
                    'for most Aurora clusters, so it has to be given explicitly.',
            'detail': text,
        }
    return {
        'stage': 'connect',
        'error': 'could not list tables: {}'.format(text),
        'hint': 'You can still deploy -- enter the table names manually.',
        'detail': text,
    }


# ── catalogue queries ──────────────────────────────────────────────────────
#
# Tuple cursors throughout, never dictionary cursors. MySQL 8 returns
# information_schema column names in UPPERCASE (`TABLE_NAME`), so dictionary
# access written as `row['table_name']` raises KeyError against a real server
# while looking perfectly reasonable. Positional access cannot drift that way.

_MYSQL_TABLES = """
SELECT TABLE_NAME, TABLE_ROWS
  FROM information_schema.TABLES
 WHERE TABLE_SCHEMA = %s AND TABLE_TYPE = 'BASE TABLE'
 ORDER BY TABLE_NAME
"""

_MYSQL_COLUMNS = """
SELECT TABLE_NAME, COLUMN_NAME, DATA_TYPE, IS_NULLABLE, COLUMN_KEY
  FROM information_schema.COLUMNS
 WHERE TABLE_SCHEMA = %s
 ORDER BY TABLE_NAME, ORDINAL_POSITION
"""

# relkind 'p' is a partitioned table (review finding M8): it holds no rows of
# its own, but is what a link names and what the loader reads. It used to be
# left out, so the preflight said such a table did not exist.
_PG_TABLES = """
SELECT c.relname,
       CASE WHEN c.reltuples < 0 THEN NULL ELSE c.reltuples::bigint END,
       c.relkind
  FROM pg_class c
  JOIN pg_namespace n ON n.oid = c.relnamespace
 WHERE n.nspname = %s AND c.relkind IN ('r', 'p')
 ORDER BY c.relname
"""

_PG_COLUMNS = """
SELECT table_name, column_name, data_type, is_nullable, is_generated
  FROM information_schema.columns
 WHERE table_schema = %s
 ORDER BY table_name, ordinal_position
"""

_PG_PRIMARY_KEYS = """
SELECT tc.table_name, kcu.column_name
  FROM information_schema.table_constraints tc
  JOIN information_schema.key_column_usage kcu
    ON tc.constraint_name = kcu.constraint_name
   AND tc.table_schema = kcu.table_schema
 WHERE tc.constraint_type = 'PRIMARY KEY' AND tc.table_schema = %s
"""

_PG_SCHEMAS = """
SELECT nspname FROM pg_namespace
 WHERE nspname NOT LIKE 'pg_%%' AND nspname <> 'information_schema'
 ORDER BY nspname
"""


# Per table: its REPLICA IDENTITY, and whether this user may INSERT into it
# (needed on the signalling table, where Debezium writes its snapshot
# watermarks). relreplident: d = default (the primary key), f = full,
# n = nothing, i = a unique index.
_PG_IDENTITY = """
SELECT c.relname, c.relreplident, has_table_privilege(c.oid, 'INSERT')
  FROM pg_class c
  JOIN pg_namespace n ON n.oid = c.relnamespace
 WHERE n.nspname = %s AND c.relkind = 'r'
"""

# Columns whose value can be stored out of line (TOASTed): extended or external
# storage, with no declared length or one above the ~2 kB at which PostgreSQL
# starts moving values out of the row. An UPDATE that leaves such a value
# unchanged does not carry it in the WAL unless the table is REPLICA IDENTITY
# FULL. A bounded varchar(50) is excluded: it can never be that large.
_PG_TOASTABLE = """
SELECT c.relname, a.attname
  FROM pg_attribute a
  JOIN pg_class c ON c.oid = a.attrelid
  JOIN pg_namespace n ON n.oid = c.relnamespace
 WHERE n.nspname = %s AND c.relkind = 'r' AND a.attnum > 0
   AND NOT a.attisdropped AND a.attstorage IN ('x', 'e')
   AND (a.atttypmod < 0 OR a.atttypmod - 4 > 2000)
 ORDER BY c.relname, a.attnum
"""

# Every publication, and every table each one sends (pg_publication_tables
# expands FOR ALL TABLES and FOR TABLES IN SCHEMA). Both are needed: a
# publication with no tables has no rows in the second.
_PG_PUBLICATIONS = 'SELECT pubname FROM pg_publication'
_PG_PUBLICATION_TABLES = 'SELECT pubname, schemaname, tablename FROM pg_publication_tables'


def _rows(connection, sql, params=()):
    cursor = connection.cursor()
    try:
        cursor.execute(sql, params)
        return list(cursor.fetchall())
    finally:
        cursor.close()


def _mysql_catalogue(connection, database):
    tables = {}
    for name, row_estimate in _rows(connection, _MYSQL_TABLES, (database,)):
        tables[name] = {'table': name, 'row_estimate': row_estimate,
                        'columns': [], 'primary_key': []}
    for name, column, data_type, nullable, key in _rows(
            connection, _MYSQL_COLUMNS, (database,)):
        entry = tables.get(name)
        if entry is None:
            continue
        entry['columns'].append({'name': column, 'type': data_type,
                                 'nullable': nullable == 'YES'})
        if key == 'PRI':
            entry['primary_key'].append(column)
    return tables


def _postgresql_catalogue(connection, schema):
    tables = {}
    for row in _rows(connection, _PG_TABLES, (schema,)):
        name, row_estimate = row[0], row[1]
        tables[name] = {'table': name, 'row_estimate': row_estimate,
                        'columns': [], 'primary_key': []}
        if len(row) > 2 and row[2] == 'p':
            tables[name]['partitioned'] = True
    for row in _rows(connection, _PG_COLUMNS, (schema,)):
        name, column, data_type, nullable = row[:4]
        generated = row[4] if len(row) > 4 else None
        entry = tables.get(name)
        if entry is None:
            continue
        entry['columns'].append({'name': column, 'type': data_type,
                                 'nullable': nullable == 'YES',
                                 'generated': str(generated or '').upper() == 'ALWAYS'})
    for name, column in _rows(connection, _PG_PRIMARY_KEYS, (schema,)):
        entry = tables.get(name)
        if entry is not None:
            entry['primary_key'].append(column)
    return tables


def _rollback(connection):
    """After a failed query PostgreSQL refuses every later statement in the
    transaction ("current transaction is aborted"), so one unreadable check
    would fail the ones after it."""
    try:
        connection.rollback()
    except Exception:  # noqa: BLE001  # nosec B110 - best effort; the next query reports
        pass


def _postgresql_capture_details(connection, schema, tables):
    """Add replica_identity, insertable and toastable_columns to each table.
    Read-only. A query that fails (an old server, a restricted user) leaves the
    fields absent, which the preflight reports as "not checked", not as a fault.
    """
    try:
        for name, ident, insertable in _rows(connection, _PG_IDENTITY, (schema,)):
            entry = tables.get(name)
            if entry is not None:
                entry['replica_identity'] = str(ident)
                entry['insertable'] = bool(insertable)
    except Exception:  # noqa: BLE001
        _rollback(connection)
        return
    try:
        for entry in tables.values():
            entry['toastable_columns'] = []
        for name, column in _rows(connection, _PG_TOASTABLE, (schema,)):
            entry = tables.get(name)
            if entry is not None:
                entry['toastable_columns'].append(column)
    except Exception:  # noqa: BLE001
        _rollback(connection)
        for entry in tables.values():
            entry.pop('toastable_columns', None)


# What each publication sends (review finding M8). publish without update or
# delete drops those changes silently; publish_via_partition_root (13+) makes
# a partitioned table's changes arrive under its own name, which is the name
# the link captures, instead of each partition's.
_PG_PUBLICATION_OPTIONS = ('SELECT pubname, pubinsert, pubupdate, pubdelete, pubviaroot '
                           'FROM pg_publication')
_PG_PUBLICATION_OPTIONS_OLD = 'SELECT pubname, pubinsert, pubupdate, pubdelete, NULL FROM pg_publication'


def _postgresql_publication_options(connection):
    """{publication: {insert, update, delete, via_root}}, or None when unreadable."""
    for sql in (_PG_PUBLICATION_OPTIONS, _PG_PUBLICATION_OPTIONS_OLD):
        try:
            return {r[0]: {'insert': bool(r[1]), 'update': bool(r[2]), 'delete': bool(r[3]),
                           'via_root': r[4]} for r in _rows(connection, sql)}
        except Exception:  # noqa: BLE001
            _rollback(connection)
    return None


def _postgresql_publications(connection):
    """{publication: ['schema.table', ...]}, or None when unreadable."""
    try:
        out = {row[0]: [] for row in _rows(connection, _PG_PUBLICATIONS)}
        for pubname, schema, table in _rows(connection, _PG_PUBLICATION_TABLES):
            out.setdefault(pubname, []).append('{}.{}'.format(schema, table))
        return out
    except Exception:  # noqa: BLE001
        _rollback(connection)
        return None


# ── capture prerequisites, checked while we are already connected ──────────
#
# These are the settings that decide whether change capture can work at all, and
# checking them here reports a problem on the form instead of in a deploy that
# fails twenty minutes later. Read-only; nothing is changed.

# ── SQL Server ─────────────────────────────────────────────────────────────
_MS_TABLES = """
SELECT t.name, SUM(p.rows), t.is_tracked_by_cdc
FROM sys.tables t
JOIN sys.schemas s ON s.schema_id = t.schema_id
LEFT JOIN sys.partitions p ON p.object_id = t.object_id AND p.index_id IN (0, 1)
WHERE s.name = %s
GROUP BY t.name, t.is_tracked_by_cdc
"""
_MS_COLUMNS = """
SELECT t.name, c.name, ty.name, c.is_nullable
FROM sys.columns c
JOIN sys.tables t ON t.object_id = c.object_id
JOIN sys.schemas s ON s.schema_id = t.schema_id
JOIN sys.types ty ON ty.user_type_id = c.user_type_id
WHERE s.name = %s
ORDER BY t.name, c.column_id
"""
_MS_PRIMARY_KEYS = """
SELECT t.name, c.name
FROM sys.indexes i
JOIN sys.index_columns ic ON ic.object_id = i.object_id AND ic.index_id = i.index_id
JOIN sys.columns c ON c.object_id = ic.object_id AND c.column_id = ic.column_id
JOIN sys.tables t ON t.object_id = i.object_id
JOIN sys.schemas s ON s.schema_id = t.schema_id
WHERE i.is_primary_key = 1 AND s.name = %s
ORDER BY t.name, ic.key_ordinal
"""
_MS_SCHEMAS = 'SELECT name FROM sys.schemas'


def _sqlserver_catalogue(connection, schema):
    tables = {}
    for name, row_estimate, tracked in _rows(connection, _MS_TABLES, (schema,)):
        tables[name] = {'table': name, 'row_estimate': row_estimate,
                        'columns': [], 'primary_key': [],
                        # Change data capture is per table: a table without it is
                        # loaded once and never updated (review MS-5).
                        'cdc_tracked': bool(tracked)}
    for name, column, data_type, nullable in _rows(connection, _MS_COLUMNS, (schema,)):
        entry = tables.get(name)
        if entry is not None:
            entry['columns'].append({'name': column, 'type': data_type,
                                     'nullable': bool(nullable)})
    for name, column in _rows(connection, _MS_PRIMARY_KEYS, (schema,)):
        entry = tables.get(name)
        if entry is not None:
            entry['primary_key'].append(column)
    return tables


def _sqlserver_prerequisites(connection):
    """Change data capture on the database, the edition, and SQL Server Agent.

    Blocks: without any of them the capture job never writes a change, and
    Debezium reports nothing (docs/prerequisites.md)."""
    checks = []
    try:
        enabled = _rows(connection, 'SELECT is_cdc_enabled FROM sys.databases '
                                    'WHERE name = DB_NAME()')[0][0]
        ok = bool(enabled)
        checks.append({
            'key': 'cdc_database',
            'name': 'change data capture is enabled on the database',
            'ok': ok, 'block': not ok,
            'detail': 'is_cdc_enabled={}'.format(int(bool(enabled))),
            'fix': None if ok else
            "Run EXEC sys.sp_cdc_enable_db (on RDS: EXEC msdb.dbo.rds_cdc_enable_db "
            "'<database>'), then enable each table with sys.sp_cdc_enable_table."})
    except Exception:  # noqa: BLE001
        checks.append({'key': 'cdc_database',
                       'name': 'change data capture is enabled on the database',
                       'ok': None, 'detail': 'could not read sys.databases'})
    try:
        edition = str(_rows(connection, "SELECT CAST(SERVERPROPERTY('Edition') "
                                        "AS nvarchar(128))")[0][0] or '')
        bad = 'express' in edition.lower() or 'web' in edition.lower()
        checks.append({
            'name': 'the edition supports change data capture',
            'ok': not bad, 'block': bad, 'detail': edition,
            'fix': None if not bad else
            'Express has no SQL Server Agent and Web has no change data capture. '
            'Use Standard or Enterprise.'})
    except Exception:  # noqa: BLE001
        pass
    try:
        rows = _rows(connection, "SELECT status_desc FROM sys.dm_server_services "
                                 "WHERE servicename LIKE 'SQL Server Agent%'")
    except Exception:  # noqa: BLE001
        rows = None      # needs VIEW SERVER STATE; not a reason to block
    if rows:
        status = str(rows[0][0] or '')
        ok = status.lower() == 'running'
        checks.append({
            'key': 'agent',
            'name': 'SQL Server Agent is running', 'ok': ok, 'block': not ok,
            'detail': 'status={}'.format(status),
            'fix': None if ok else
            'Start SQL Server Agent. The change data capture job runs in it; '
            'without it nothing is captured, silently.'})
    return checks


# The database's change data capture job, cdc.<database>_capture. Agent can be
# running while this job is stopped or disabled: Debezium then keeps polling the
# change tables and writing heartbeats, sys.dm_cdc_errors stays empty, and
# nothing new is ever captured. sysjobactivity keeps a row per job per Agent
# session and old sessions keep stop_execution_date NULL forever, so only the
# current session's row says whether the job is running. The verify task runs
# the same query (verify.py MSSQL_CAPTURE_JOB_SQL; a test keeps them equal).
MS_CAPTURE_JOB_SQL = """
SELECT j.name, j.enabled, c.continuous,
       CASE WHEN a.start_execution_date IS NOT NULL AND a.stop_execution_date IS NULL
            THEN 1 ELSE 0 END AS running
FROM msdb.dbo.cdc_jobs c
JOIN msdb.dbo.sysjobs j ON j.job_id = c.job_id
LEFT JOIN msdb.dbo.sysjobactivity a ON a.job_id = c.job_id
 AND a.session_id = (SELECT MAX(session_id) FROM msdb.dbo.syssessions)
WHERE c.database_id = DB_ID() AND c.job_type = N'capture'
"""


def _sqlserver_capture_job(connection):
    """{'readable': True, 'jobs': [{name, enabled, continuous, running}]}, or
    {'readable': False, 'error': <exception class name>}. Never raises.

    Reading msdb needs SELECT on cdc_jobs, sysjobs and sysjobactivity, which a
    least-privilege link user may lack; the preflight then warns instead of
    blocking. Only the class name is kept, so no driver text (which could hold
    connection details) leaves this module."""
    try:
        rows = _rows(connection, MS_CAPTURE_JOB_SQL)
    except Exception as exc:  # noqa: BLE001
        return {'readable': False, 'error': type(exc).__name__}
    jobs = []
    for row in rows:
        name, enabled, continuous, running = row[:4]
        jobs.append({'name': str(name), 'enabled': bool(enabled),
                     'continuous': bool(continuous), 'running': bool(running)})
    return {'readable': True, 'jobs': jobs}


# ── Oracle ─────────────────────────────────────────────────────────────────
_ORA_TABLES = 'SELECT table_name, num_rows FROM all_tables WHERE owner = :1'
_ORA_COLUMNS = ('SELECT table_name, column_name, data_type, nullable FROM all_tab_columns '
                'WHERE owner = :1 ORDER BY table_name, column_id')
_ORA_PRIMARY_KEYS = """
SELECT cc.table_name, cc.column_name
FROM all_constraints c
JOIN all_cons_columns cc ON cc.owner = c.owner AND cc.constraint_name = c.constraint_name
WHERE c.constraint_type = 'P' AND c.owner = :1
ORDER BY cc.table_name, cc.position
"""
_ORA_ALL_COLUMN_LOGGING = ("SELECT table_name FROM all_log_groups WHERE owner = :1 "
                           "AND log_group_type = 'ALL COLUMN LOGGING'")
_ORA_DATABASE = ('SELECT log_mode, supplemental_log_data_min, supplemental_log_data_all, cdb '
                 'FROM v$database')


def _oracle_catalogue(connection, schema):
    tables = {}
    for name, row_estimate in _rows(connection, _ORA_TABLES, (schema,)):
        tables[name] = {'table': name, 'row_estimate': row_estimate,
                        'columns': [], 'primary_key': []}
    for name, column, data_type, nullable in _rows(connection, _ORA_COLUMNS, (schema,)):
        entry = tables.get(name)
        if entry is not None:
            entry['columns'].append({'name': column, 'type': data_type,
                                     'nullable': nullable == 'Y'})
    for name, column in _rows(connection, _ORA_PRIMARY_KEYS, (schema,)):
        entry = tables.get(name)
        if entry is not None:
            entry['primary_key'].append(column)
    return tables


def _oracle_capture_details(connection, schema, tables):
    """Per-table all-column supplemental logging, unless the database logs all
    columns already. Without it an UPDATE carries only the changed columns, and
    the sink writes the others as empty (review OR-1)."""
    try:
        row = _rows(connection, _ORA_DATABASE)[0]
    except Exception:  # noqa: BLE001
        return
    if str(row[2] or '').upper() == 'YES':
        for entry in tables.values():
            entry['all_columns_logged'] = True
        return
    try:
        logged = {r[0] for r in _rows(connection, _ORA_ALL_COLUMN_LOGGING, (schema,))}
    except Exception:  # noqa: BLE001
        return
    for name, entry in tables.items():
        entry['all_columns_logged'] = name in logged


def _oracle_prerequisites(connection):
    """Archive logging, minimal supplemental logging and a non-CDB database.

    Blocks: LogMiner reads archived redo, Debezium refuses to start without
    minimal supplemental logging, and a CDB needs settings ECDL does not set
    (review OR-4)."""
    try:
        log_mode, minimal, _all, cdb = _rows(connection, _ORA_DATABASE)[0]
    except Exception:  # noqa: BLE001
        return [{'name': 'Oracle logging settings', 'ok': None,
                 'detail': 'could not read v$database (the user needs SELECT on it, '
                           'as Debezium does)'}]
    checks = []
    ok = str(log_mode or '').upper() == 'ARCHIVELOG'
    checks.append({
        'name': 'the database is in ARCHIVELOG mode', 'ok': ok, 'block': not ok,
        'detail': 'log_mode={}'.format(log_mode),
        'fix': None if ok else
        'Turn on archive logging (on RDS: set a backup retention period of at '
        'least one day).'})
    ok = str(minimal or '').upper() in ('YES', 'IMPLICIT')
    checks.append({
        'name': 'minimal supplemental logging is on', 'ok': ok, 'block': not ok,
        'detail': 'supplemental_log_data_min={}'.format(minimal),
        'fix': None if ok else
        "ALTER DATABASE ADD SUPPLEMENTAL LOG DATA (on RDS: EXEC "
        "rdsadmin.rdsadmin_util.alter_supplemental_logging('ADD'))."})
    ok = str(cdb or 'NO').upper() != 'YES'
    checks.append({
        'name': 'the database is not a multitenant container (CDB)',
        'ok': ok, 'block': not ok, 'detail': 'cdb={}'.format(cdb),
        'fix': None if ok else 'ECDL captures from non-CDB Oracle only.'})
    return checks


def _mysql_prerequisites(connection):
    checks = []
    try:
        row = _rows(connection,
                    'SELECT @@binlog_format, @@binlog_row_image, @@log_bin')[0]
        binlog_format, row_image, log_bin = row[0], row[1], row[2]
    except Exception:  # noqa: BLE001
        return [{'name': 'binary log', 'ok': None,
                 'detail': 'could not read the binary log settings'}]

    enabled = str(log_bin) in ('1', 'ON', 'True', 'true')
    checks.append({
        'name': 'binary logging',
        'ok': enabled,
        'detail': 'log_bin={}'.format(log_bin),
        'fix': None if enabled else
               'Enable binary logging. On Aurora MySQL set the cluster parameter '
               'binlog_format to ROW; on RDS MySQL set backup retention above 0.',
    })
    checks.append({
        'name': 'binlog_format is ROW',
        'ok': str(binlog_format).upper() == 'ROW',
        'detail': 'binlog_format={}'.format(binlog_format),
        'fix': None if str(binlog_format).upper() == 'ROW' else
               'Set binlog_format=ROW in the cluster parameter group. STATEMENT '
               'and MIXED do not carry the row values change capture needs.',
    })
    checks.append({
        'name': 'binlog_row_image is FULL',
        'ok': str(row_image).upper() == 'FULL',
        'detail': 'binlog_row_image={}'.format(row_image),
        'fix': None if str(row_image).upper() == 'FULL' else
               'Set binlog_row_image=FULL. MINIMAL omits unchanged columns, so '
               'cached rows would be written with missing fields.',
    })
    checks.append(_mysql_binlog_retention(connection))
    checks.append(_mysql_gtid(connection))
    checks.extend(c for c in (_mysql_row_value_options(connection),
                              _mysql_replication_grants(connection)) if c)
    return checks


def _mysql_row_value_options(connection):
    """Review finding M8: PARTIAL_JSON logs only the changed part of a JSON
    column, which Debezium cannot turn into the whole value."""
    try:
        rows = _rows(connection, 'SELECT @@binlog_row_value_options')
        value = rows[0][0] if rows and len(rows[0]) == 1 else None
    except Exception:  # noqa: BLE001
        return None    # MySQL 5.7 has no such setting
    if value is not None and not isinstance(value, str):
        return None
    partial = 'PARTIAL_JSON' in str(value or '').upper()
    return {
        'name': 'binlog_row_value_options is empty',
        'ok': not partial,
        'block': True,
        'detail': 'binlog_row_value_options={}'.format(value or "''"),
        'fix': None if not partial else
               "Set binlog_row_value_options to '' (empty). With PARTIAL_JSON an "
               'update of a JSON column logs only the change, and the cached '
               'value would be wrong.',
    }


def _mysql_replication_grants(connection):
    """Review finding M8: without REPLICATION SLAVE and REPLICATION CLIENT the
    deploy went ahead and Debezium failed reading the binlog."""
    try:
        grants = ' '.join(str(r[0]) for r in _rows(connection, 'SHOW GRANTS FOR CURRENT_USER()')).upper()
    except Exception:  # noqa: BLE001
        return None
    if 'GRANT ' not in grants:
        return None    # nothing readable: not checked, rather than failed
    everything = 'ALL PRIVILEGES ON *.*' in grants
    slave = everything or 'REPLICATION SLAVE' in grants or 'REPLICATION REPLICA' in grants
    client = everything or 'REPLICATION CLIENT' in grants
    ok = slave and client
    return {
        'name': 'the user may read the binlog',
        'ok': ok,
        'block': True,
        'detail': 'REPLICATION SLAVE: {}, REPLICATION CLIENT: {}'.format(
            'yes' if slave else 'no', 'yes' if client else 'no'),
        'fix': None if ok else
               "GRANT REPLICATION SLAVE, REPLICATION CLIENT ON *.* TO '<the CDC user>'@'%';",
    }


def _mysql_gtid(connection):
    """GTID mode: what lets capture survive a change of writer (Jira story F008).

    Without GTIDs, Debezium's stored position is a binlog file name and offset,
    which exist only on the server that wrote them. After a writer change that
    does not carry that binlog over (an RDS blue/green switchover, a failover to
    a server with its own binlog, a restore) the stored position means nothing
    there: capture resumes at the wrong place or not at all, and changes can be
    skipped. With GTIDs Debezium finds its place on any server of the
    topology. A block (`'block': True`), not a warning, when it can be read and
    is off; unknown (MariaDB has no gtid_mode, or no permission) is neither.
    """
    name = 'GTID mode is ON'
    try:
        rows = _rows(connection, 'SELECT @@gtid_mode, @@enforce_gtid_consistency')
    except Exception:  # noqa: BLE001
        rows = []
    if not rows:
        return {'name': name, 'ok': None,
                'detail': 'could not read gtid_mode (MariaDB has no such setting)'}
    mode, enforce = rows[0][0], rows[0][1]
    ok = str(mode).upper() == 'ON' and str(enforce).upper() in ('ON', '1')
    return {
        'name': name,
        'ok': ok,
        'block': True,
        'detail': 'gtid_mode={}, enforce_gtid_consistency={}'.format(mode, enforce),
        'fix': None if ok else
               ('Set gtid-mode=ON and enforce_gtid_consistency=ON in the parameter '
                'group (Aurora MySQL: the cluster parameter group) and reboot. '
                'Without GTIDs the position Debezium stores is a binlog file and '
                'offset that exist only on the current writer, so after a blue/green '
                'switchover, a failover or a restore capture resumes at the wrong '
                'place and changes can be skipped.'),
    }


# How long the source must keep its change log for capture to survive a pause.
# The bulk load holds capture paused, and an outage or a failed deploy can leave
# it stopped; changes the connector has not read yet exist ONLY in the log, so a
# log purged before capture resumes is permanent loss with no error at the time.
MIN_LOG_RETENTION_HOURS = 24


def _mysql_binlog_retention(connection):
    """Binary log retention: RDS/Aurora's setting, else the server's own."""
    name = 'binary logs retained >= {}h'.format(MIN_LOG_RETENTION_HOURS)
    hours, origin = None, None
    try:
        for row in _rows(connection, 'CALL mysql.rds_show_configuration'):
            if str(row[0]).lower() == 'binlog retention hours':
                hours, origin = row[1], 'rds'
                break
    except Exception:  # noqa: BLE001
        pass   # not RDS/Aurora, or no permission: fall back to the server setting
    if origin is None:
        try:
            rows = _rows(connection, 'SELECT @@binlog_expire_logs_seconds')
        except Exception:  # noqa: BLE001
            rows = []
        if not rows:
            return {'name': name, 'ok': None, 'key': 'log_retention',
                    'retention_hours': None,
                    'detail': 'could not read the binary log retention'}
        seconds = rows[0][0]
        hours, origin = (int(seconds) / 3600.0 if seconds else None), 'server'

    fix = ("CALL mysql.rds_set_configuration('binlog retention hours', {});"
           .format(MIN_LOG_RETENTION_HOURS) if origin == 'rds' else
           'SET PERSIST binlog_expire_logs_seconds = {};'.format(
               MIN_LOG_RETENTION_HOURS * 3600))
    if hours in (None, '', 'NULL'):
        # retention_hours is what the pause estimate (preflight.pause_findings)
        # compares with. RDS NULL purges as soon as nothing needs the logs, and
        # a paused connector does not count, so it is 0. A server setting of 0
        # may mean "never expire", so it is unknown.
        return {'name': name, 'ok': False, 'key': 'log_retention',
                'retention_hours': 0.0 if origin == 'rds' else None,
                'origin': origin,
                'detail': 'binlog retention hours is NULL' if origin == 'rds'
                          else 'binlog_expire_logs_seconds is 0',
                'fix': ('{} With no retention, RDS and Aurora purge binary logs '
                        'as soon as nothing else needs them, so changes made while '
                        'capture is paused for the bulk load or stopped by an '
                        'outage can be gone before it resumes -- lost, with no '
                        'error at the time.'.format(fix))
                       if origin == 'rds' else
                       ('{} 0 can mean the logs are never expired (disk grows) on '
                        'MySQL 8 servers configured with expire_logs_days; check '
                        'both.'.format(fix))}
    hours = float(hours)
    ok = hours >= MIN_LOG_RETENTION_HOURS
    return {'name': name, 'ok': ok, 'key': 'log_retention',
            'retention_hours': hours, 'origin': origin,
            'detail': 'binary logs retained {:g}h'.format(hours),
            'fix': None if ok else
                   ('{} Capture that is paused or down for longer than {:g}h '
                    'loses the changes from that window.'.format(fix, hours))}


def _postgresql_prerequisites(connection):
    checks = []
    try:
        wal_level = _rows(connection, "SELECT current_setting('wal_level')")[0][0]
    except Exception:  # noqa: BLE001
        return [{'name': 'wal_level', 'ok': None,
                 'detail': 'could not read wal_level'}]
    ok = str(wal_level).lower() == 'logical'
    checks.append({
        'name': 'wal_level is logical',
        'ok': ok,
        'detail': 'wal_level={}'.format(wal_level),
        'fix': None if ok else
               'Set rds.logical_replication=1 in the parameter group and reboot. '
               'Without it PostgreSQL emits no logical decoding stream.',
    })
    checks.extend(_postgresql_slot_checks(connection))
    checks.extend(c for c in (_postgresql_replication_role(connection),) if c)
    return checks


_PG_REPLICATION_ROLE = """
SELECT r.rolreplication OR r.rolsuper OR EXISTS (
         SELECT 1 FROM pg_roles g
          WHERE g.rolname = 'rds_replication' AND pg_has_role(r.oid, g.oid, 'member'))
  FROM pg_roles r WHERE r.rolname = current_user
"""


def _postgresql_replication_role(connection):
    """Review finding M8: a user without REPLICATION (rds_replication on RDS)
    cannot open the replication connection Debezium reads changes on."""
    try:
        rows = _rows(connection, _PG_REPLICATION_ROLE)
    except Exception:  # noqa: BLE001
        _rollback(connection)
        return None
    if not rows or not isinstance(rows[0][0], bool):
        return None
    ok = rows[0][0]
    return {
        'name': 'the user may replicate',
        'ok': ok,
        'block': True,
        'detail': 'REPLICATION or rds_replication: {}'.format('yes' if ok else 'no'),
        'fix': None if ok else
               'GRANT rds_replication TO <the CDC user>; (outside RDS: ALTER ROLE '
               '<the CDC user> REPLICATION;)',
    }


def _postgresql_capacity(connection):
    """Review finding M8: every link needs a free replication slot and a free
    WAL sender. With none, Debezium failed at start ("all replication slots
    are in use" / "number of requested standby connections exceeds
    max_wal_senders") after the deploy had already paused nothing to load."""
    checks = []
    try:
        row = _rows(connection, "SELECT current_setting('max_replication_slots')::int, "
                                "(SELECT count(*) FROM pg_replication_slots), "
                                "current_setting('max_wal_senders')::int, "
                                "(SELECT count(*) FROM pg_stat_replication)")[0]
        slots, used, senders, active = (int(v) for v in row)
    except Exception:  # noqa: BLE001
        _rollback(connection)
        return checks
    checks.append({
        'name': 'a replication slot is free',
        'ok': used < slots,
        'detail': '{} of max_replication_slots={} in use'.format(used, slots),
        'fix': None if used < slots else
               'Raise max_replication_slots in the parameter group (reboot), or drop '
               'a slot no link uses. A link that is already deployed has its slot.',
    })
    checks.append({
        'name': 'a WAL sender is free',
        'ok': active < senders,
        'detail': '{} of max_wal_senders={} in use'.format(active, senders),
        'fix': None if active < senders else
               'Raise max_wal_senders in the parameter group (reboot).',
    })
    return checks


def _postgresql_slot_checks(connection):
    """WAL retention for replication slots, and slots that no connector is reading.

    A slot makes PostgreSQL keep WAL until the slot's reader confirms it, which
    is what lets capture survive a pause. Two ways that goes wrong:
      * max_slot_wal_keep_size is finite: if capture falls further behind than
        that, PostgreSQL INVALIDATES the slot and the changes are lost.
      * a slot with no reader (a deleted link, a stopped connector) keeps WAL
        forever and eventually fills the disk.
    """
    checks = []
    try:
        keep = _rows(connection, "SELECT current_setting('max_slot_wal_keep_size')")
        keep = keep[0][0] if keep else None
    except Exception:  # noqa: BLE001
        keep = None    # PostgreSQL 12 and older have no such setting
    if keep is not None:
        unlimited = str(keep).strip() in ('-1', '-1MB')
        checks.append({
            'name': 'replication slots never invalidated',
            'ok': unlimited,
            # Read by preflight.pause_findings. The limit is WAL size, not
            # time, so it cannot be compared with the pause directly.
            'key': 'slot_wal_keep',
            'slot_wal_keep_size': None if unlimited else str(keep).strip(),
            'detail': 'max_slot_wal_keep_size={}'.format(keep),
            'fix': None if unlimited else
                   ('Set max_slot_wal_keep_size=-1 (or large enough for the '
                    'longest pause you expect). When capture falls behind by '
                    'more than {}, PostgreSQL invalidates the slot and the '
                    'changes it held are lost; the link then needs a full '
                    'reload.'.format(keep)),
        })
    try:
        idle = [r[0] for r in _rows(
            connection,
            "SELECT slot_name FROM pg_replication_slots "
            "WHERE NOT active AND slot_type = 'logical'")]
    except Exception:  # noqa: BLE001
        idle = None
    checks.extend(_postgresql_capacity(connection))
    if idle is not None:
        checks.append({
            'name': 'no abandoned replication slots',
            'ok': not idle,
            'detail': ('inactive logical slots: ' + ', '.join(idle)) if idle
                      else 'no inactive logical slots',
            'fix': None if not idle else
                   ('An inactive slot keeps WAL until the disk fills. If no link '
                    'uses it any more: SELECT pg_drop_replication_slot(\'<name>\'); '
                    '(a slot is inactive briefly while its connector restarts, so '
                    'check before dropping)'),
        })
    return checks


# ── entry point ────────────────────────────────────────────────────────────

def list_tables(source_arn, secret_arn, database=None, schema=None, region=None,
                clients=None, driver=None, source_cfg=None):
    """Tables, columns, primary keys and capture prerequisites for a source.

    Always returns a dict. `listed` says whether the catalogue was read; when it
    is false, `error` and `hint` say why and what to do instead, because the
    fallback (type the names) is always available and the deployment does not
    depend on this working.
    """
    if clients is None:
        clients = Clients(region=region)
    # An external source has no ARN: its engine, host and port are in the link.
    external = (source_cfg or {}).get('kind') == 'external'
    source = (describe_external_source(source_cfg) if external
              else describe_source(clients, source_arn))
    family = engine_family(source.get('engine_raw'))
    facts = ENGINE_FACTS[family]

    # Which name the catalogue is keyed on differs by engine, and the link schema
    # already carries both.
    if facts['qualify_with'] == 'database':
        namespace = database or source.get('database_name')
        namespace_kind = 'database'
    else:
        namespace = schema or facts['default_schema']
        namespace_kind = 'schema'

    base = {
        'listed': False,
        'engine': family,
        'engine_label': facts['label'],
        'qualify_with': facts['qualify_with'],
        'namespace': namespace,
        'namespace_kind': namespace_kind,
        'endpoint': source.get('endpoint'),
        'port': source.get('port'),
        'tables': [],
        'schemas': [],
        'prerequisites': [],
    }

    if driver is None:
        driver, package = _import_driver(family)
        if driver is None:
            # A supported engine we cannot inspect from here. Distinguished from
            # "unsupported engine" because the pipeline itself handles this
            # engine -- only this convenience is missing.
            return dict(base, stage='driver',
                        error='the control plane has no {} driver installed, so '
                              'it cannot list this database\'s tables'.format(
                                  facts['label']),
                        hint='Enter the table names manually. Deployment is '
                             'unaffected: the pipeline connects with its own '
                             'driver. To enable listing, add {} to '
                             'backend/requirements.txt.'.format(package))

    if not namespace and family != 'oracle':
        return dict(base, stage='input',
                    error='no {} to inspect'.format(namespace_kind),
                    hint='Set source.{} in the link. RDS reports no default '
                         'database name for most Aurora clusters, which is why '
                         'it has to be given.'.format(namespace_kind))

    username, password = read_credential(
        clients, secret_arn, json_key=(source_cfg or {}).get('secret_json_key'))
    # A secret holding only a password is the common shape, so the username falls
    # back to the admin user RDS reported. Resolution already surfaces that name.
    username = username or source.get('username')
    if not username:
        return dict(base, stage='input',
                    error='no database username is known',
                    hint='Either the secret needs a "username" field or '
                         'source.username must be set in the link.')

    if family == 'oracle':
        # Unquoted Oracle names are upper case; the schema defaults to the user's.
        namespace = (namespace or username).upper()
        base['namespace'] = namespace
    connect_database = database or source.get('database_name')
    if family == 'postgresql' and not connect_database:
        # PostgreSQL has no concept of connecting without a database, and the
        # catalogue is per-database, so there is nothing sensible to guess.
        return dict(base, stage='input',
                    error='PostgreSQL needs a database name to connect to',
                    hint='Set source.database in the link.')

    connection = None
    try:
        connection = _connect(family, driver, source.get('endpoint'),
                              source.get('port'), username, password,
                              connect_database, tls=source.get('tls', True) is not False)
    except ResolutionError:
        raise
    except Exception as exc:  # noqa: BLE001
        return dict(base, **_classify(family, exc, source.get('endpoint'),
                                      source.get('port'), username, password))

    try:
        publications = publication_options = capture_job = None
        if family == 'mysql':
            tables = _mysql_catalogue(connection, namespace)
            prerequisites = _mysql_prerequisites(connection)
            schemas = []
        elif family == 'sqlserver':
            tables = _sqlserver_catalogue(connection, namespace)
            prerequisites = _sqlserver_prerequisites(connection)
            schemas = [row[0] for row in _rows(connection, _MS_SCHEMAS)]
            # Last, so a failure here cannot abort the queries above.
            capture_job = _sqlserver_capture_job(connection)
        elif family == 'oracle':
            tables = _oracle_catalogue(connection, namespace)
            prerequisites = _oracle_prerequisites(connection)
            schemas = []
            _oracle_capture_details(connection, namespace, tables)
        else:
            tables = _postgresql_catalogue(connection, namespace)
            prerequisites = _postgresql_prerequisites(connection)
            schemas = [row[0] for row in _rows(connection, _PG_SCHEMAS)]
            # Last, so a failure here cannot abort the queries above.
            _postgresql_capture_details(connection, namespace, tables)
            publications = _postgresql_publications(connection)
            publication_options = _postgresql_publication_options(connection)
    except Exception as exc:  # noqa: BLE001
        return dict(base, stage='query',
                    error='connected, but could not read the catalogue: {}'.format(
                        _scrub(exc, password)),
                    hint='The database user needs read access to the system '
                         'catalogue.')
    finally:
        # The password goes out of scope with the function; the connection must be
        # closed explicitly or a failed request leaks a session.
        try:
            if connection is not None:
                connection.close()
        except Exception:  # noqa: BLE001
            pass

    listed = []
    for entry in sorted(tables.values(), key=lambda t: t['table']):
        # A missing primary key is worth reporting now rather than discovering later:
        # the sink keys every cached row on the primary key, and the bulk loader
        # splits work by primary-key range. Neither has anything to use without
        # one.
        entry['capturable'] = bool(entry['primary_key'])
        if not entry['primary_key']:
            entry['warning'] = (
                'no primary key, so there is no key to cache each row under and '
                'no range for the initial load to split on')
        listed.append(entry)

    extra = {}
    if family == 'postgresql':
        # For the preflight's publication and grant checks. The user is the
        # one these checks ran as: the link's own credential.
        extra = {'publications': publications, 'user': username,
                 'publication_options': publication_options}
    elif family == 'sqlserver':
        # For the preflight's capture job check (preflight.py
        # sqlserver_capture_findings).
        extra = {'capture_job': capture_job}
    return dict(base, listed=True, tables=listed, schemas=schemas,
                prerequisites=prerequisites,
                count=len(listed), **extra)
