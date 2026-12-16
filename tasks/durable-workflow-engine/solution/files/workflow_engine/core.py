"""Reference implementation of the durable workflow engine, contract v3.

Every public operation runs in one short SQLite transaction.  Every committed
change to a task or workflow image is accompanied, in the same transaction, by
an event whose ``detail`` carries the complete post-change image.
"""
from __future__ import annotations

import json
import math
import os
import sqlite3
import threading
import time
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any


class WorkflowConflict(Exception):
    pass


class InvalidWorkflow(Exception):
    pass


class InvalidTransition(Exception):
    pass


class LeaseLost(Exception):
    pass


SCHEMA_VERSION = 3
LEGACY_VERSION = 1
TASK_STATUSES = ('blocked', 'queued', 'running', 'succeeded', 'failed', 'cancelled')
WORKFLOW_STATUSES = ('active', 'succeeded', 'failed', 'cancelled')
SPEC_FIELDS = frozenset({
    'name', 'payload', 'depends_on', 'priority', 'max_attempts', 'available_at',
    'schedule_at', 'deadline_at', 'queue', 'tenant_id', 'input_from',
    'wait_for_signal', 'compensation',
})
CHILD_FIELDS = SPEC_FIELDS - {'tenant_id'}
COMPENSATION_PREFIX = 'compensation:'


@dataclass(frozen=True)
class Task:
    id: int
    workflow_id: int
    key: str
    name: str
    payload: Any
    status: str
    priority: int
    attempts: int
    max_attempts: int
    available_at: float
    lease_until: float | None
    worker_id: str | None
    result: Any
    error: str | None
    created_at: float
    updated_at: float
    fencing_token: int = 0
    queue_name: str = 'default'
    tenant_id: str = 'default'
    deadline_at: float | None = None
    schedule_at: float | None = None
    input_from: list = None  # type: ignore[assignment]
    wait_signal: str | None = None
    parent_task_id: int | None = None
    compensation: Any = None


@dataclass(frozen=True)
class Workflow:
    id: int
    name: str
    idempotency_key: str
    status: str
    created_at: float
    updated_at: float
    tenant_id: str = 'default'
    deadline_at: float | None = None
    paused: bool = False
    parent_workflow_id: int | None = None
    parent_task_id: int | None = None


@dataclass(frozen=True)
class Event:
    seq: int
    workflow_id: int
    task_id: int | None
    kind: str
    at: float
    detail: Any


# --------------------------------------------------------------------------- validation

def _dumps(value: Any, field: str) -> str:
    try:
        return json.dumps(value, sort_keys=True, separators=(',', ':'), ensure_ascii=False, allow_nan=False)
    except (TypeError, ValueError) as exc:
        raise ValueError(f'{field} must be finite JSON data') from exc


def _number(value: Any, field: str) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise TypeError(f'{field} must be a number')
    value = float(value)
    if not math.isfinite(value):
        raise ValueError(f'{field} must be finite')
    return value


def _now(value: Any) -> float:
    return time.time() if value is None else _number(value, 'now')


def _text(value: Any, field: str) -> str:
    if not isinstance(value, str):
        raise TypeError(f'{field} must be a string')
    if not value.strip():
        raise ValueError(f'{field} must not be blank')
    return value


def _int(value: Any, field: str, low: int, high: int) -> int:
    if isinstance(value, bool) or not isinstance(value, int):
        raise TypeError(f'{field} must be an integer')
    if not low <= value <= high:
        raise ValueError(f'{field} must be between {low} and {high}')
    return value


def _ident(value: Any, field: str) -> int:
    if isinstance(value, bool) or not isinstance(value, int):
        raise TypeError(f'{field} must be an integer id')
    return value


def _key(value: Any, field: str) -> str:
    if not isinstance(value, str) or not value.strip():
        raise InvalidWorkflow(f'{field} must be a non-blank string')
    return value


def _payload(value: Any, field: str) -> dict:
    if value is None:
        value = {}
    if not isinstance(value, dict):
        raise InvalidWorkflow(f'{field} must be a JSON object')
    for key in value:
        if not isinstance(key, str):
            raise InvalidWorkflow(f'{field} keys must be strings')
        if key.startswith('_'):
            raise InvalidWorkflow(f'{field} key {key!r} is reserved')
    _dumps(value, field)
    return json.loads(_dumps(value, field))


def _key_list(value: Any, field: str) -> list[str]:
    if not isinstance(value, list) or any(not isinstance(x, str) or not x.strip() for x in value):
        raise InvalidWorkflow(f'{field} must be a list of task keys')
    if len(value) != len(set(value)):
        raise InvalidWorkflow(f'{field} contains duplicates')
    return sorted(value)


def _normalize_specs(tasks: Any, *, default_tenant: str | None, allowed: frozenset) -> dict[str, dict]:
    """Validate task specs (without graph checks) and resolve defaults."""
    if not isinstance(tasks, dict) or not tasks:
        raise InvalidWorkflow('tasks must be a non-empty mapping')
    out: dict[str, dict] = {}
    for key in sorted(tasks, key=lambda k: (not isinstance(k, str), str(k))):
        spec = tasks[key]
        _key(key, 'task key')
        if not isinstance(spec, dict):
            raise InvalidWorkflow(f'task {key!r}: spec must be a mapping')
        unknown = set(spec) - allowed
        if unknown:
            raise InvalidWorkflow(f'task {key!r}: unknown fields {sorted(map(str, unknown))}')
        deps = _key_list(spec.get('depends_on', []), f'{key}.depends_on')
        if key in deps:
            raise InvalidWorkflow(f'task {key!r}: self dependency')
        input_from = _key_list(spec.get('input_from', []), f'{key}.input_from')
        if not set(input_from) <= set(deps):
            raise InvalidWorkflow(f'task {key!r}: input_from must be a subset of depends_on')
        name = spec.get('name', key)
        if not isinstance(name, str) or not name.strip():
            raise InvalidWorkflow(f'task {key!r}: name must be a non-blank string')
        wait = spec.get('wait_for_signal')
        if wait is not None and (not isinstance(wait, str) or not wait.strip()):
            raise InvalidWorkflow(f'task {key!r}: wait_for_signal must be a non-blank string')
        queue = spec.get('queue', 'default')
        if not isinstance(queue, str) or not queue.strip():
            raise InvalidWorkflow(f'task {key!r}: queue must be a non-blank string')
        tenant = spec.get('tenant_id', default_tenant)
        if not isinstance(tenant, str) or not tenant.strip():
            raise InvalidWorkflow(f'task {key!r}: tenant_id must be a non-blank string')
        payload = _payload(spec.get('payload', {}), f'{key}.payload')
        priority = _int(spec.get('priority', 0), f'{key}.priority', -1000, 1000)
        max_attempts = _int(spec.get('max_attempts', 3), f'{key}.max_attempts', 1, 100)
        available_at = None if spec.get('available_at') is None else _number(spec['available_at'], f'{key}.available_at')
        schedule_at = None if spec.get('schedule_at') is None else _number(spec['schedule_at'], f'{key}.schedule_at')
        deadline_at = None if spec.get('deadline_at') is None else _number(spec['deadline_at'], f'{key}.deadline_at')
        compensation = spec.get('compensation')
        if compensation is not None:
            compensation = json.loads(_dumps(compensation, f'{key}.compensation'))
        out[key] = {
            'name': name, 'payload': payload, 'depends_on': deps, 'priority': priority,
            'max_attempts': max_attempts, 'available_at': available_at, 'schedule_at': schedule_at,
            'deadline_at': deadline_at, 'queue': queue, 'tenant_id': tenant,
            'input_from': input_from, 'wait_for_signal': wait, 'compensation': compensation,
        }
    return out


def _check_acyclic(edges: dict[str, list[str]]) -> None:
    state: dict[str, int] = {}
    for root in sorted(edges):
        if state.get(root):
            continue
        stack = [(root, iter(edges.get(root, ())))]
        state[root] = 1
        while stack:
            node, it = stack[-1]
            nxt = next(it, None)
            if nxt is None:
                state[node] = 2
                stack.pop()
                continue
            mark = state.get(nxt, 0)
            if mark == 1:
                raise InvalidWorkflow('dependency graph contains a cycle')
            if mark == 0:
                state[nxt] = 1
                stack.append((nxt, iter(edges.get(nxt, ()))))


def _validate_graph(specs: dict[str, dict]) -> None:
    keys = set(specs)
    for key, spec in specs.items():
        missing = set(spec['depends_on']) - keys
        if missing:
            raise InvalidWorkflow(f'task {key!r}: unknown dependencies {sorted(missing)}')
    _check_acyclic({k: v['depends_on'] for k, v in specs.items()})


def _parse_legacy_time(text: Any) -> float:
    if not isinstance(text, str) or not text.strip():
        raise ValueError('legacy timestamp must be text')
    raw = text.strip()
    if raw.endswith('Z') or raw.endswith('z'):
        raw = raw[:-1] + '+00:00'
    moment = datetime.fromisoformat(raw)
    if moment.tzinfo is None:
        moment = moment.replace(tzinfo=timezone.utc)
    return moment.timestamp()


# --------------------------------------------------------------------------- schema

SCHEMA = '''
CREATE TABLE workflows(
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    name TEXT NOT NULL,
    idempotency_key TEXT NOT NULL UNIQUE,
    definition_json TEXT NOT NULL,
    status TEXT NOT NULL,
    paused INTEGER NOT NULL DEFAULT 0,
    tenant_id TEXT NOT NULL,
    deadline_at REAL,
    parent_workflow_id INTEGER,
    parent_task_id INTEGER,
    parent_attempt INTEGER,
    migrated INTEGER NOT NULL DEFAULT 0,
    created_at REAL NOT NULL,
    updated_at REAL NOT NULL
);
CREATE TABLE tasks(
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    workflow_id INTEGER NOT NULL REFERENCES workflows(id),
    task_key TEXT NOT NULL,
    name TEXT NOT NULL,
    payload_json TEXT NOT NULL,
    status TEXT NOT NULL,
    priority INTEGER NOT NULL,
    attempts INTEGER NOT NULL,
    max_attempts INTEGER NOT NULL,
    available_at REAL NOT NULL,
    schedule_at REAL,
    deadline_at REAL,
    lease_until REAL,
    worker_id TEXT,
    result_json TEXT,
    error TEXT,
    fencing_token INTEGER NOT NULL DEFAULT 0,
    queue_name TEXT NOT NULL,
    tenant_id TEXT NOT NULL,
    input_from_json TEXT NOT NULL DEFAULT '[]',
    wait_signal TEXT,
    signal_consumed INTEGER NOT NULL DEFAULT 0,
    compensation_json TEXT,
    parent_task_id INTEGER,
    expanded INTEGER NOT NULL DEFAULT 0,
    succeeded_seq INTEGER,
    created_at REAL NOT NULL,
    updated_at REAL NOT NULL,
    UNIQUE(workflow_id, task_key)
);
CREATE TABLE dependencies(
    workflow_id INTEGER NOT NULL,
    task_key TEXT NOT NULL,
    depends_on TEXT NOT NULL,
    PRIMARY KEY(workflow_id, task_key, depends_on)
);
CREATE INDEX dependencies_reverse ON dependencies(workflow_id, depends_on);
CREATE TABLE task_claims(
    task_id INTEGER NOT NULL,
    attempt INTEGER NOT NULL,
    worker_id TEXT NOT NULL,
    PRIMARY KEY(task_id, attempt)
);
CREATE INDEX task_claims_worker ON task_claims(task_id, worker_id);
CREATE TABLE events(
    seq INTEGER PRIMARY KEY AUTOINCREMENT,
    workflow_id INTEGER NOT NULL,
    task_id INTEGER,
    kind TEXT NOT NULL,
    at REAL NOT NULL,
    detail_json TEXT NOT NULL
);
CREATE INDEX events_workflow ON events(workflow_id, seq);
CREATE TABLE signals(
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    workflow_id INTEGER NOT NULL,
    name TEXT NOT NULL,
    payload_json TEXT NOT NULL,
    consumed_by INTEGER
);
CREATE INDEX signals_pending ON signals(workflow_id, name, consumed_by, id);
CREATE TABLE limits(
    scope TEXT NOT NULL,
    scope_key TEXT NOT NULL,
    max_running INTEGER NOT NULL,
    PRIMARY KEY(scope, scope_key)
);
CREATE TABLE tenant_stamps(tenant_id TEXT PRIMARY KEY, stamp INTEGER NOT NULL);
CREATE TABLE meta(key TEXT PRIMARY KEY, value INTEGER NOT NULL);
CREATE TABLE snapshots(workflow_id INTEGER PRIMARY KEY, through_seq INTEGER NOT NULL, snapshot_json TEXT NOT NULL);
CREATE INDEX tasks_schedule ON tasks(status, tenant_id, priority DESC, available_at, id);
CREATE INDEX tasks_workflow_status ON tasks(workflow_id, status);
CREATE INDEX tasks_lease ON tasks(status, lease_until);
CREATE INDEX tasks_deadline ON tasks(deadline_at) WHERE deadline_at IS NOT NULL;
CREATE INDEX tasks_parent ON tasks(parent_task_id) WHERE parent_task_id IS NOT NULL;
CREATE INDEX workflows_deadline ON workflows(status, deadline_at);
CREATE INDEX workflows_parent ON workflows(parent_workflow_id);
CREATE INDEX workflows_parent_task ON workflows(parent_task_id);
'''

LEGACY_WF_STATUS = {'running': 'active', 'done': 'succeeded', 'error': 'failed', 'cancelled': 'cancelled'}
LEGACY_JOB_STATUS = {'leased': 'running', 'done': 'succeeded', 'error': 'failed', 'cancelled': 'cancelled'}


class WorkflowEngine:
    """SQLite-backed durable DAG workflow engine (contract v3)."""

    def __init__(self, db_path, lease_seconds=30):
        self.lease_seconds = _number(lease_seconds, 'lease_seconds')
        if self.lease_seconds <= 0:
            raise ValueError('lease_seconds must be positive')
        if not isinstance(db_path, (str, os.PathLike)):
            raise TypeError('db_path must be a path')
        if str(db_path) == ':memory:' or str(db_path).startswith('file::memory:'):
            raise ValueError('a persistent database file is required')
        self.db_path = str(Path(db_path).expanduser())
        Path(self.db_path).resolve().parent.mkdir(parents=True, exist_ok=True)
        self._closed = False
        self._lock = threading.RLock()
        self._conn: sqlite3.Connection | None = None
        self._pid = None
        self._open_schema()

    # ------------------------------------------------------------------ plumbing
    def _connection(self) -> sqlite3.Connection:
        if self._closed:
            raise RuntimeError('engine is closed')
        if self._conn is None or self._pid != os.getpid():
            conn = sqlite3.connect(self.db_path, timeout=30, isolation_level=None, check_same_thread=False)
            conn.row_factory = sqlite3.Row
            conn.execute('PRAGMA busy_timeout=30000')
            conn.execute('PRAGMA foreign_keys=ON')
            self._conn = conn
            self._pid = os.getpid()
        return self._conn

    def _run(self, fn, *, mode='IMMEDIATE'):
        with self._lock:
            c = self._connection()
            c.execute(f'BEGIN {mode}')
            try:
                value = fn(c)
            except BaseException:
                c.execute('ROLLBACK')
                raise
            c.execute('COMMIT')
            return value

    def _read(self, fn):
        with self._lock:
            c = self._connection()
            c.execute('BEGIN')
            try:
                return fn(c)
            finally:
                c.execute('COMMIT')

    def _open_schema(self) -> None:
        def init(c):
            version = c.execute('PRAGMA user_version').fetchone()[0]
            tables = {r[0] for r in c.execute("SELECT name FROM sqlite_master WHERE type='table'")}
            if version == SCHEMA_VERSION:
                return
            if version == 0:
                if tables - {'sqlite_sequence'}:
                    raise RuntimeError('unrecognized database: user_version 0 with existing tables')
                for statement in SCHEMA.split(';'):
                    if statement.strip():
                        c.execute(statement)
                c.execute("INSERT INTO meta(key,value) VALUES('claim_counter',0)")
                c.execute(f'PRAGMA user_version={SCHEMA_VERSION}')
                return
            if version == LEGACY_VERSION:
                try:
                    self._migrate_legacy(c)
                except (ValueError, TypeError, KeyError, InvalidWorkflow, json.JSONDecodeError) as exc:
                    raise RuntimeError(f'legacy database cannot be migrated: {exc}') from None
                return
            raise RuntimeError(f'unsupported schema version {version}')
        try:
            with self._lock:
                c = self._connection()
                c.execute('BEGIN EXCLUSIVE')
                try:
                    init(c)
                except BaseException:
                    c.execute('ROLLBACK')
                    raise
                c.execute('COMMIT')
                c.execute('PRAGMA journal_mode=WAL')
        except BaseException:
            self._close_connection()
            raise

    def _close_connection(self):
        if self._conn is not None and self._pid == os.getpid():
            try:
                self._conn.close()
            except Exception:
                pass
        self._conn = None

    # ------------------------------------------------------------------ images & events
    @staticmethod
    def _task_image(r) -> dict:
        return {
            'key': r['task_key'], 'status': r['status'], 'attempts': r['attempts'],
            'fencing_token': r['fencing_token'], 'worker_id': r['worker_id'],
            'lease_until': r['lease_until'], 'available_at': r['available_at'],
            'payload': json.loads(r['payload_json']),
            'result': None if r['result_json'] is None else json.loads(r['result_json']),
            'error': r['error'], 'updated_at': r['updated_at'],
        }

    @staticmethod
    def _wf_image(r) -> dict:
        return {'status': r['status'], 'paused': bool(r['paused']), 'updated_at': r['updated_at']}

    def _insert_event(self, c, wid, tid, kind, now, detail) -> int:
        cur = c.execute('INSERT INTO events(workflow_id,task_id,kind,at,detail_json) VALUES(?,?,?,?,?)',
                        (wid, tid, kind, now, _dumps(detail, 'event detail')))
        return cur.lastrowid

    def _task_event(self, c, tid, kind, now, **extra) -> int:
        r = c.execute('SELECT * FROM tasks WHERE id=?', (tid,)).fetchone()
        detail = dict(extra)
        detail['task'] = self._task_image(r)
        return self._insert_event(c, r['workflow_id'], tid, kind, now, detail)

    def _wf_event(self, c, wid, kind, now, **extra) -> int:
        r = c.execute('SELECT * FROM workflows WHERE id=?', (wid,)).fetchone()
        detail = dict(extra)
        detail['workflow'] = self._wf_image(r)
        return self._insert_event(c, wid, None, kind, now, detail)

    def _set_task(self, c, tid, now, **fields) -> None:
        fields['updated_at'] = now
        cols = ','.join(f'{k}=?' for k in fields)
        c.execute(f'UPDATE tasks SET {cols} WHERE id=?', (*fields.values(), tid))

    def _set_wf(self, c, wid, now, **fields) -> None:
        fields['updated_at'] = now
        cols = ','.join(f'{k}=?' for k in fields)
        c.execute(f'UPDATE workflows SET {cols} WHERE id=?', (*fields.values(), wid))

    @staticmethod
    def _to_task(r) -> Task | None:
        if r is None:
            return None
        return Task(
            r['id'], r['workflow_id'], r['task_key'], r['name'], json.loads(r['payload_json']), r['status'],
            r['priority'], r['attempts'], r['max_attempts'], r['available_at'], r['lease_until'], r['worker_id'],
            None if r['result_json'] is None else json.loads(r['result_json']), r['error'], r['created_at'],
            r['updated_at'], r['fencing_token'], r['queue_name'], r['tenant_id'], r['deadline_at'], r['schedule_at'],
            json.loads(r['input_from_json']), r['wait_signal'], r['parent_task_id'],
            None if r['compensation_json'] is None else json.loads(r['compensation_json']),
        )

    @staticmethod
    def _to_wf(r) -> Workflow | None:
        if r is None:
            return None
        return Workflow(r['id'], r['name'], r['idempotency_key'], r['status'], r['created_at'], r['updated_at'],
                        r['tenant_id'], r['deadline_at'], bool(r['paused']), r['parent_workflow_id'], r['parent_task_id'])

    def _task_row(self, c, tid):
        return c.execute('SELECT * FROM tasks WHERE id=?', (tid,)).fetchone()

    def _wf_row(self, c, wid):
        return c.execute('SELECT * FROM workflows WHERE id=?', (wid,)).fetchone()

    # ------------------------------------------------------------------ core procedures
    def _insert_tasks(self, c, wid, specs: dict[str, dict], now, *, parent_task_id=None, kind='task_created'):
        """Insert tasks in ascending key order; release those whose prerequisites are met."""
        ids = {}
        for key in sorted(specs):
            s = specs[key]
            cur = c.execute(
                'INSERT INTO tasks(workflow_id,task_key,name,payload_json,status,priority,attempts,max_attempts,'
                'available_at,schedule_at,deadline_at,queue_name,tenant_id,input_from_json,wait_signal,'
                'compensation_json,parent_task_id,created_at,updated_at) '
                "VALUES(?,?,?,?,'blocked',?,0,?,?,?,?,?,?,?,?,?,?,?,?)",
                (wid, key, s['name'], _dumps(s['payload'], 'payload'), s['priority'], s['max_attempts'],
                 now if s['available_at'] is None else s['available_at'], s['schedule_at'], s['deadline_at'],
                 s['queue'], s['tenant_id'], _dumps(s['input_from'], 'input_from'), s['wait_for_signal'],
                 None if s['compensation'] is None else _dumps(s['compensation'], 'compensation'),
                 parent_task_id, now, now))
            ids[key] = cur.lastrowid
            for dep in s['depends_on']:
                c.execute('INSERT INTO dependencies(workflow_id,task_key,depends_on) VALUES(?,?,?)', (wid, key, dep))
        for key in sorted(specs):
            tid = ids[key]
            if self._deps_succeeded(c, wid, key) and not specs[key]['wait_for_signal'] and not specs[key]['input_from']:
                self._set_task(c, tid, now, status='queued')
            self._task_event(c, tid, kind, now)
        for key in sorted(specs):
            row = self._task_row(c, ids[key])
            if row['status'] == 'blocked' and self._deps_succeeded(c, wid, key):
                self._try_release(c, row, now)
        return ids

    def _deps_succeeded(self, c, wid, key) -> bool:
        r = c.execute("SELECT 1 FROM dependencies d JOIN tasks t ON t.workflow_id=d.workflow_id AND t.task_key=d.depends_on "
                      "WHERE d.workflow_id=? AND d.task_key=? AND t.status!='succeeded' LIMIT 1", (wid, key)).fetchone()
        return r is None

    def _try_release(self, c, row, now) -> bool:
        """Move a blocked task whose dependencies all succeeded to queued (consuming a signal if needed)."""
        payload = json.loads(row['payload_json'])
        updates = {}
        if row['wait_signal'] and not row['signal_consumed']:
            sig = c.execute('SELECT id,payload_json FROM signals WHERE workflow_id=? AND name=? AND consumed_by IS NULL '
                            'ORDER BY id LIMIT 1', (row['workflow_id'], row['wait_signal'])).fetchone()
            if sig is None:
                return False
            c.execute('UPDATE signals SET consumed_by=? WHERE id=?', (row['id'], sig['id']))
            payload['_signal'] = json.loads(sig['payload_json'])
            updates['signal_consumed'] = 1
        sources = json.loads(row['input_from_json'])
        if sources:
            inputs = {}
            for src in sources:
                dep = c.execute('SELECT result_json FROM tasks WHERE workflow_id=? AND task_key=?',
                                (row['workflow_id'], src)).fetchone()
                inputs[src] = None if dep['result_json'] is None else json.loads(dep['result_json'])
            payload['_inputs'] = inputs
        self._set_task(c, row['id'], now, status='queued', payload_json=_dumps(payload, 'payload'), **updates)
        self._task_event(c, row['id'], 'task_unblocked', now)
        return True

    def _after_success(self, c, row, now) -> None:
        wid = row['workflow_id']
        wf = self._wf_row(c, wid)
        if wf['status'] != 'active':
            return
        dependents = c.execute("SELECT t.* FROM dependencies d JOIN tasks t ON t.workflow_id=d.workflow_id AND t.task_key=d.task_key "
                               "WHERE d.workflow_id=? AND d.depends_on=? AND t.status='blocked' ORDER BY t.id",
                               (wid, row['task_key'])).fetchall()
        for dep in dependents:
            if self._deps_succeeded(c, wid, dep['task_key']):
                self._try_release(c, self._task_row(c, dep['id']), now)
        self._maybe_succeed(c, wid, now)

    def _maybe_succeed(self, c, wid, now) -> None:
        wf = self._wf_row(c, wid)
        if wf['status'] != 'active':
            return
        if c.execute("SELECT 1 FROM tasks WHERE workflow_id=? AND status!='succeeded' LIMIT 1", (wid,)).fetchone():
            return
        self._set_wf(c, wid, now, status='succeeded')
        self._wf_event(c, wid, 'workflow_succeeded', now)

    def _cancel_tasks(self, c, wid, now, statuses, reason) -> int:
        marks = ','.join('?' * len(statuses))
        rows = c.execute(f'SELECT id FROM tasks WHERE workflow_id=? AND status IN ({marks}) ORDER BY id',
                         (wid, *statuses)).fetchall()
        for r in rows:
            self._set_task(c, r['id'], now, status='cancelled', worker_id=None, lease_until=None, error=reason)
            self._task_event(c, r['id'], 'task_cancelled', now, reason=reason)
        return len(rows)

    def _cancel_workflow(self, c, wid, now, reason) -> int:
        wf = self._wf_row(c, wid)
        if wf is None or wf['status'] != 'active':
            return 0
        count = self._cancel_tasks(c, wid, now, ('blocked', 'queued'), reason)
        self._set_wf(c, wid, now, status='cancelled')
        self._wf_event(c, wid, 'workflow_cancelled', now, reason=reason)
        self._cancel_children(c, wid, now)
        return count

    def _cancel_children(self, c, wid, now) -> None:
        for child in c.execute("SELECT id FROM workflows WHERE parent_workflow_id=? AND status='active' ORDER BY id",
                               (wid,)).fetchall():
            self._cancel_workflow(c, child['id'], now, 'ancestor_terminated')

    def _fail_workflow(self, c, wid, now, reason, *, cancel_running=False) -> None:
        wf = self._wf_row(c, wid)
        if wf is None or wf['status'] != 'active':
            return
        statuses = ('blocked', 'queued', 'running') if cancel_running else ('blocked', 'queued')
        self._cancel_tasks(c, wid, now, statuses, reason)
        self._set_wf(c, wid, now, status='failed')
        self._wf_event(c, wid, 'workflow_failed', now, reason=reason)
        self._cancel_children(c, wid, now)
        self._schedule_compensation(c, wid, now)

    def _schedule_compensation(self, c, wid, now) -> None:
        wf = self._wf_row(c, wid)
        rows = c.execute("SELECT * FROM tasks WHERE workflow_id=? AND status='succeeded' AND compensation_json IS NOT NULL "
                         'ORDER BY succeeded_seq DESC', (wid,)).fetchall()
        if not rows:
            return
        key = COMPENSATION_PREFIX + wf['idempotency_key']
        if c.execute('SELECT 1 FROM workflows WHERE idempotency_key=?', (key,)).fetchone():
            return
        specs = {}
        for index, r in enumerate(rows):
            task_key = f'c{index:03d}'
            specs[task_key] = {
                'name': f'compensate {r["task_key"]}',
                'payload': {'action': json.loads(r['compensation_json']), 'original_task': r['task_key'],
                            'original_result': None if r['result_json'] is None else json.loads(r['result_json'])},
                'depends_on': [f'c{index - 1:03d}'] if index else [], 'priority': 0, 'max_attempts': 3,
                'available_at': None, 'schedule_at': None, 'deadline_at': None, 'queue': r['queue_name'],
                'tenant_id': r['tenant_id'], 'input_from': [], 'wait_for_signal': None, 'compensation': None,
            }
        definition = {'kind': 'compensation', 'for': wf['idempotency_key']}
        cur = c.execute("INSERT INTO workflows(name,idempotency_key,definition_json,status,tenant_id,created_at,updated_at) "
                        "VALUES(?,?,?,'active',?,?,?)",
                        (COMPENSATION_PREFIX + wf['name'], key, _dumps(definition, 'definition'), wf['tenant_id'], now, now))
        cid = cur.lastrowid
        self._wf_event(c, cid, 'workflow_submitted', now, compensation_for=wf['idempotency_key'])
        self._insert_tasks(c, cid, specs, now)

    def _end_attempt_children(self, c, row, now) -> None:
        """Cancel active sub-workflows spawned by the attempt that is ending."""
        for child in c.execute("SELECT id FROM workflows WHERE parent_task_id=? AND parent_attempt=? AND status='active' "
                               'ORDER BY id', (row['id'], row['attempts'])).fetchall():
            self._cancel_workflow(c, child['id'], now, 'parent_attempt_ended')

    def _terminal_fail_task(self, c, row, now, error, kind='task_failed') -> None:
        self._set_task(c, row['id'], now, status='failed', worker_id=None, lease_until=None, error=error)
        self._task_event(c, row['id'], kind, now)
        wf = self._wf_row(c, row['workflow_id'])
        if wf['status'] == 'active':
            self._fail_workflow(c, row['workflow_id'], now, 'task_failed')

    def _attempt_ended(self, c, row, now, error, *, retry_at, kind) -> None:
        """A running attempt ended unsuccessfully (explicit fail or lease expiry)."""
        wf = self._wf_row(c, row['workflow_id'])
        if wf['status'] != 'active':
            self._set_task(c, row['id'], now, status='cancelled', worker_id=None, lease_until=None, error=error)
            self._task_event(c, row['id'], 'task_cancelled', now, reason='workflow_terminal')
            return
        if row['attempts'] >= row['max_attempts'] or row['expanded']:
            self._end_attempt_children(c, row, now)
            self._terminal_fail_task(c, row, now, error)
            return
        self._end_attempt_children(c, row, now)
        self._set_task(c, row['id'], now, status='queued', worker_id=None, lease_until=None, error=error,
                       available_at=retry_at)
        self._task_event(c, row['id'], kind, now)

    def _maintenance(self, c, now) -> None:
        for wf in c.execute("SELECT id FROM workflows WHERE status='active' AND deadline_at IS NOT NULL AND deadline_at<=? "
                            'ORDER BY id', (now,)).fetchall():
            self._fail_workflow(c, wf['id'], now, 'workflow_deadline_exceeded', cancel_running=True)
        for r in c.execute("SELECT id FROM tasks WHERE status='running' AND lease_until<=? ORDER BY id", (now,)).fetchall():
            row = self._task_row(c, r['id'])
            if row['status'] != 'running':
                continue
            self._attempt_ended(c, row, now, 'lease expired', retry_at=now, kind='task_lease_expired')
        for r in c.execute("SELECT id FROM tasks WHERE deadline_at IS NOT NULL AND deadline_at<=? "
                           "AND status IN ('blocked','queued','running') ORDER BY id", (now,)).fetchall():
            row = self._task_row(c, r['id'])
            if row['status'] not in ('blocked', 'queued', 'running'):
                continue
            wf = self._wf_row(c, row['workflow_id'])
            if wf['status'] != 'active':
                self._set_task(c, row['id'], now, status='cancelled', worker_id=None, lease_until=None,
                               error='task deadline exceeded')
                self._task_event(c, row['id'], 'task_cancelled', now, reason='workflow_terminal')
                continue
            if row['status'] == 'running':
                self._end_attempt_children(c, row, now)
            self._terminal_fail_task(c, row, now, 'task deadline exceeded')

    def _select(self, c, now):
        running_q = dict(c.execute("SELECT queue_name, COUNT(*) FROM tasks WHERE status='running' GROUP BY queue_name").fetchall())
        running_t = dict(c.execute("SELECT tenant_id, COUNT(*) FROM tasks WHERE status='running' GROUP BY tenant_id").fetchall())
        limits = {(r['scope'], r['scope_key']): r['max_running'] for r in c.execute('SELECT * FROM limits')}
        tenants = c.execute("SELECT x.tenant_id AS tenant_id, COALESCE(s.stamp,0) AS stamp FROM "
                            "(SELECT DISTINCT tenant_id FROM tasks WHERE status='queued') x "
                            'LEFT JOIN tenant_stamps s ON s.tenant_id=x.tenant_id ORDER BY stamp, x.tenant_id').fetchall()
        for tenant in tenants:
            tid = tenant['tenant_id']
            limit = limits.get(('tenant', tid))
            if limit is not None and running_t.get(tid, 0) >= limit:
                continue
            cur = c.execute("SELECT t.id, t.queue_name FROM tasks t JOIN workflows w ON w.id=t.workflow_id "
                            "WHERE t.status='queued' AND t.tenant_id=? AND t.available_at<=? "
                            "AND (t.schedule_at IS NULL OR t.schedule_at<=?) AND w.status='active' AND w.paused=0 "
                            'ORDER BY t.priority DESC, t.available_at ASC, t.id ASC', (tid, now, now))
            for cand in cur:
                qlimit = limits.get(('queue', cand['queue_name']))
                if qlimit is not None and running_q.get(cand['queue_name'], 0) >= qlimit:
                    continue
                return cand['id']
        return None

    def _owned(self, c, task_id, worker_id, now, fencing_token):
        row = self._task_row(c, task_id)
        if row is None:
            raise InvalidTransition('unknown task')
        if row['status'] != 'running' or row['worker_id'] != worker_id:
            raise LeaseLost('worker does not hold the lease')
        if row['lease_until'] is None or row['lease_until'] <= now:
            raise LeaseLost('lease expired')
        if row['deadline_at'] is not None and row['deadline_at'] <= now:
            raise LeaseLost('task deadline exceeded')
        wf = self._wf_row(c, row['workflow_id'])
        if wf['deadline_at'] is not None and wf['deadline_at'] <= now:
            raise LeaseLost('workflow deadline exceeded')
        if fencing_token is not None:
            if fencing_token != row['fencing_token']:
                raise LeaseLost('stale fencing token')
        elif c.execute('SELECT 1 FROM task_claims WHERE task_id=? AND worker_id=? AND attempt<?',
                       (task_id, worker_id, row['attempts'])).fetchone():
            raise LeaseLost('fencing token required for a reused worker identity')
        return row

    @staticmethod
    def _token(value):
        if value is None:
            return None
        if isinstance(value, bool) or not isinstance(value, int):
            raise TypeError('fencing_token must be an integer')
        return value

    # ------------------------------------------------------------------ public API
    def submit(self, name, tasks, *, idempotency_key, now=None, tenant_id='default', deadline_at=None):
        name = _text(name, 'name')
        key = _text(idempotency_key, 'idempotency_key')
        if key.startswith(COMPENSATION_PREFIX):
            raise ValueError('idempotency keys starting with "compensation:" are reserved')
        tenant_id = _text(tenant_id, 'tenant_id')
        now = _now(now)
        deadline_at = None if deadline_at is None else _number(deadline_at, 'deadline_at')
        specs = _normalize_specs(tasks, default_tenant=tenant_id, allowed=SPEC_FIELDS)
        _validate_graph(specs)
        definition = _dumps({'name': name, 'tenant_id': tenant_id, 'deadline_at': deadline_at, 'tasks': specs,
                             'parent_task_id': None}, 'definition')

        def op(c):
            old = c.execute('SELECT * FROM workflows WHERE idempotency_key=?', (key,)).fetchone()
            if old is not None:
                return self._idempotent_match(old, name, definition)
            cur = c.execute("INSERT INTO workflows(name,idempotency_key,definition_json,status,tenant_id,deadline_at,"
                            "created_at,updated_at) VALUES(?,?,?,'active',?,?,?,?)",
                            (name, key, definition, tenant_id, deadline_at, now, now))
            wid = cur.lastrowid
            self._wf_event(c, wid, 'workflow_submitted', now)
            self._insert_tasks(c, wid, specs, now)
            return self._to_wf(self._wf_row(c, wid))
        return self._run(op)

    def _idempotent_match(self, old, name, definition):
        if old['migrated']:
            if old['name'] == name:
                return self._to_wf(old)
            raise WorkflowConflict('idempotency key belongs to a different workflow')
        if old['name'] != name or old['definition_json'] != definition:
            raise WorkflowConflict('idempotency key belongs to a different workflow')
        return self._to_wf(old)

    def claim(self, worker_id, *, now=None):
        worker_id = _text(worker_id, 'worker_id')
        now = _now(now)

        def op(c):
            self._maintenance(c, now)
            tid = self._select(c, now)
            if tid is None:
                return None
            row = self._task_row(c, tid)
            counter = c.execute("SELECT value FROM meta WHERE key='claim_counter'").fetchone()[0] + 1
            c.execute("UPDATE meta SET value=? WHERE key='claim_counter'", (counter,))
            c.execute('INSERT INTO tenant_stamps(tenant_id,stamp) VALUES(?,?) ON CONFLICT(tenant_id) DO UPDATE SET stamp=excluded.stamp',
                      (row['tenant_id'], counter))
            attempt = row['attempts'] + 1
            self._set_task(c, tid, now, status='running', attempts=attempt, fencing_token=row['fencing_token'] + 1,
                           worker_id=worker_id, lease_until=now + self.lease_seconds)
            c.execute('INSERT OR REPLACE INTO task_claims(task_id,attempt,worker_id) VALUES(?,?,?)', (tid, attempt, worker_id))
            self._task_event(c, tid, 'task_claimed', now)
            return self._to_task(self._task_row(c, tid))
        return self._run(op)

    def tick(self, *, now=None):
        now = _now(now)
        self._run(lambda c: self._maintenance(c, now))
        return None

    def heartbeat(self, task_id, worker_id, *, now=None, lease_seconds=None, fencing_token=None):
        task_id = _ident(task_id, 'task_id')
        worker_id = _text(worker_id, 'worker_id')
        now = _now(now)
        duration = self.lease_seconds if lease_seconds is None else _number(lease_seconds, 'lease_seconds')
        if duration <= 0:
            raise ValueError('lease_seconds must be positive')
        token = self._token(fencing_token)

        def op(c):
            self._owned(c, task_id, worker_id, now, token)
            self._set_task(c, task_id, now, lease_until=now + duration)
            self._task_event(c, task_id, 'task_heartbeat', now)
            return self._to_task(self._task_row(c, task_id))
        return self._run(op)

    def complete(self, task_id, worker_id, result=None, *, now=None, fencing_token=None):
        task_id = _ident(task_id, 'task_id')
        worker_id = _text(worker_id, 'worker_id')
        now = _now(now)
        result_json = _dumps(result, 'result')
        token = self._token(fencing_token)

        def op(c):
            row = self._owned(c, task_id, worker_id, now, token)
            children = c.execute('SELECT status FROM workflows WHERE parent_task_id=? AND parent_attempt=?',
                                 (task_id, row['attempts'])).fetchall()
            if any(ch['status'] != 'succeeded' for ch in children):
                raise InvalidTransition('a sub-workflow of this attempt has not succeeded')
            if c.execute("SELECT 1 FROM tasks WHERE parent_task_id=? AND status!='succeeded' LIMIT 1", (task_id,)).fetchone():
                raise InvalidTransition('dynamic child tasks have not all succeeded')
            self._set_task(c, task_id, now, status='succeeded', result_json=result_json, error=None,
                           worker_id=None, lease_until=None)
            seq = self._task_event(c, task_id, 'task_succeeded', now)
            c.execute('UPDATE tasks SET succeeded_seq=? WHERE id=?', (seq, task_id))
            self._after_success(c, self._task_row(c, task_id), now)
            return self._to_task(self._task_row(c, task_id))
        return self._run(op)

    def fail(self, task_id, worker_id, error, *, retry_delay=0, now=None, fencing_token=None):
        task_id = _ident(task_id, 'task_id')
        worker_id = _text(worker_id, 'worker_id')
        error = _text(error, 'error')
        delay = _number(retry_delay, 'retry_delay')
        if delay < 0:
            raise ValueError('retry_delay must be non-negative')
        now = _now(now)
        token = self._token(fencing_token)

        def op(c):
            row = self._owned(c, task_id, worker_id, now, token)
            self._attempt_ended(c, row, now, error, retry_at=now + delay, kind='task_retry_scheduled')
            return self._to_task(self._task_row(c, task_id))
        return self._run(op)

    def cancel(self, workflow_id, *, now=None):
        workflow_id = _ident(workflow_id, 'workflow_id')
        now = _now(now)

        def op(c):
            wf = self._wf_row(c, workflow_id)
            if wf is None:
                raise InvalidTransition('unknown workflow')
            if wf['status'] != 'active':
                raise InvalidTransition('workflow is terminal')
            return self._cancel_workflow(c, workflow_id, now, 'cancelled')
        return self._run(op)

    def expand(self, task_id, worker_id, children, *, now=None, fencing_token=None):
        task_id = _ident(task_id, 'task_id')
        worker_id = _text(worker_id, 'worker_id')
        now = _now(now)
        token = self._token(fencing_token)

        def op(c):
            parent = self._owned(c, task_id, worker_id, now, token)
            wid = parent['workflow_id']
            if self._wf_row(c, wid)['status'] != 'active':
                raise InvalidTransition('workflow is not active')
            specs = _normalize_specs(children, default_tenant=parent['tenant_id'], allowed=CHILD_FIELDS)
            existing = {r['task_key']: r for r in c.execute('SELECT * FROM tasks WHERE workflow_id=?', (wid,))}
            if set(specs) & set(existing):
                raise WorkflowConflict('child key already exists in the workflow')
            for key, spec in specs.items():
                for dep in spec['depends_on']:
                    if dep not in specs and dep not in existing:
                        raise InvalidWorkflow(f'child {key!r}: unknown dependency {dep!r}')
            edges = {k: list(v['depends_on']) for k, v in specs.items()}
            for r in c.execute('SELECT task_key, depends_on FROM dependencies WHERE workflow_id=?', (wid,)):
                edges.setdefault(r['task_key'], []).append(r['depends_on'])
            # an expanding task completes only after every one of its dynamic children succeeds
            by_id = {r['id']: k for k, r in existing.items()}
            for k, r in existing.items():
                if r['parent_task_id'] is not None and r['parent_task_id'] in by_id:
                    edges.setdefault(by_id[r['parent_task_id']], []).append(k)
            edges.setdefault(parent['task_key'], []).extend(specs)
            _check_acyclic(edges)
            self._set_task(c, task_id, now, expanded=1)
            self._insert_tasks(c, wid, specs, now, parent_task_id=task_id)
            self._task_event(c, task_id, 'task_expanded', now, children=sorted(specs))
            return sorted(specs)
        return self._run(op)

    def add_fan_in(self, workflow_id, task_key, child_keys, *, payload=None, now=None):
        workflow_id = _ident(workflow_id, 'workflow_id')
        now = _now(now)

        def op(c):
            wf = self._wf_row(c, workflow_id)
            if wf is None or wf['status'] != 'active':
                raise InvalidTransition('workflow is not active')
            key = _key(task_key, 'task_key')
            deps = _key_list(child_keys, 'child_keys')
            if not deps:
                raise InvalidWorkflow('child_keys must not be empty')
            body = _payload(payload, 'payload')
            known = {r['task_key'] for r in c.execute('SELECT task_key FROM tasks WHERE workflow_id=?', (workflow_id,))}
            if not set(deps) <= known:
                raise InvalidWorkflow('fan-in references unknown task keys')
            if key in known:
                raise WorkflowConflict('task key already exists')
            spec = {'name': key, 'payload': body, 'depends_on': deps, 'priority': 0, 'max_attempts': 3,
                    'available_at': None, 'schedule_at': None, 'deadline_at': None, 'queue': 'default',
                    'tenant_id': wf['tenant_id'], 'input_from': [], 'wait_for_signal': None, 'compensation': None}
            ids = self._insert_tasks(c, workflow_id, {key: spec}, now)
            return ids[key]
        return self._run(op)

    def set_concurrency_limit(self, scope, scope_key, max_running):
        if scope not in ('queue', 'tenant'):
            raise ValueError("scope must be 'queue' or 'tenant'")
        scope_key = _text(scope_key, 'scope_key')
        if max_running is not None:
            max_running = _int(max_running, 'max_running', 1, 10 ** 9)

        def op(c):
            if max_running is None:
                c.execute('DELETE FROM limits WHERE scope=? AND scope_key=?', (scope, scope_key))
            else:
                c.execute('INSERT INTO limits(scope,scope_key,max_running) VALUES(?,?,?) '
                          'ON CONFLICT(scope,scope_key) DO UPDATE SET max_running=excluded.max_running',
                          (scope, scope_key, max_running))
        self._run(op)
        return None

    def _set_paused(self, workflow_id, now, paused):
        workflow_id = _ident(workflow_id, 'workflow_id')
        now = _now(now)

        def op(c):
            wf = self._wf_row(c, workflow_id)
            if wf is None or wf['status'] != 'active':
                raise InvalidTransition('workflow is not active')
            if bool(wf['paused']) != paused:
                self._set_wf(c, workflow_id, now, paused=int(paused))
                self._wf_event(c, workflow_id, 'workflow_paused' if paused else 'workflow_resumed', now)
            return self._to_wf(self._wf_row(c, workflow_id))
        return self._run(op)

    def pause(self, workflow_id, *, now=None):
        return self._set_paused(workflow_id, now, True)

    def resume(self, workflow_id, *, now=None):
        return self._set_paused(workflow_id, now, False)

    def send_signal(self, workflow_id, name, payload=None, *, now=None):
        workflow_id = _ident(workflow_id, 'workflow_id')
        name = _text(name, 'name')
        body = _dumps(payload, 'payload')
        now = _now(now)

        def op(c):
            wf = self._wf_row(c, workflow_id)
            if wf is None or wf['status'] != 'active':
                raise InvalidTransition('workflow is not active')
            c.execute('INSERT INTO signals(workflow_id,name,payload_json) VALUES(?,?,?)', (workflow_id, name, body))
            self._wf_event(c, workflow_id, 'signal_received', now, signal=name)
            released = 0
            waiting = c.execute("SELECT id, task_key FROM tasks WHERE workflow_id=? AND status='blocked' AND wait_signal=? "
                                'AND signal_consumed=0 ORDER BY id', (workflow_id, name)).fetchall()
            for w in waiting:
                if not self._deps_succeeded(c, workflow_id, w['task_key']):
                    continue
                if not self._try_release(c, self._task_row(c, w['id']), now):
                    break
                released += 1
            return released
        return self._run(op)

    def spawn_subworkflow(self, parent_task_id, worker_id, name, tasks, *, idempotency_key, now=None,
                          deadline_at=None, fencing_token=None):
        parent_task_id = _ident(parent_task_id, 'parent_task_id')
        worker_id = _text(worker_id, 'worker_id')
        name = _text(name, 'name')
        key = _text(idempotency_key, 'idempotency_key')
        if key.startswith(COMPENSATION_PREFIX):
            raise ValueError('idempotency keys starting with "compensation:" are reserved')
        now = _now(now)
        deadline_at = None if deadline_at is None else _number(deadline_at, 'deadline_at')
        token = self._token(fencing_token)

        def op(c):
            parent = self._owned(c, parent_task_id, worker_id, now, token)
            pwf = self._wf_row(c, parent['workflow_id'])
            if pwf['status'] != 'active':
                raise InvalidTransition('parent workflow is not active')
            tenant = pwf['tenant_id']
            specs = _normalize_specs(tasks, default_tenant=tenant, allowed=SPEC_FIELDS)
            _validate_graph(specs)
            definition = _dumps({'name': name, 'tenant_id': tenant, 'deadline_at': deadline_at, 'tasks': specs,
                                 'parent_task_id': parent_task_id}, 'definition')
            old = c.execute('SELECT * FROM workflows WHERE idempotency_key=?', (key,)).fetchone()
            if old is not None:
                return self._idempotent_match(old, name, definition)
            cur = c.execute("INSERT INTO workflows(name,idempotency_key,definition_json,status,tenant_id,deadline_at,"
                            "parent_workflow_id,parent_task_id,parent_attempt,created_at,updated_at) "
                            "VALUES(?,?,?,'active',?,?,?,?,?,?,?)",
                            (name, key, definition, tenant, deadline_at, parent['workflow_id'], parent_task_id,
                             parent['attempts'], now, now))
            cid = cur.lastrowid
            self._wf_event(c, cid, 'workflow_submitted', now)
            self._insert_tasks(c, cid, specs, now)
            self._wf_event(c, parent['workflow_id'], 'subworkflow_spawned', now, child=key, parent_task=parent['task_key'])
            return self._to_wf(self._wf_row(c, cid))
        return self._run(op)

    # ------------------------------------------------------------------ history
    def _live_projection(self, c, wid) -> dict:
        wf = self._wf_row(c, wid)
        tasks = {r['task_key']: self._task_image(r) for r in c.execute('SELECT * FROM tasks WHERE workflow_id=? ORDER BY id', (wid,))}
        return {'workflow': self._wf_image(wf), 'tasks': tasks}

    def _take_snapshot(self, c, wid, now) -> dict:
        if self._wf_row(c, wid) is None:
            raise InvalidTransition('unknown workflow')
        seq = self._wf_event(c, wid, 'snapshot_created', now)
        snap = self._live_projection(c, wid)
        snap['through_seq'] = seq
        c.execute('INSERT INTO snapshots(workflow_id,through_seq,snapshot_json) VALUES(?,?,?) '
                  'ON CONFLICT(workflow_id) DO UPDATE SET through_seq=excluded.through_seq, snapshot_json=excluded.snapshot_json',
                  (wid, seq, _dumps(snap, 'snapshot')))
        return snap

    def snapshot(self, workflow_id, *, now=None):
        workflow_id = _ident(workflow_id, 'workflow_id')
        now = _now(now)
        return self._run(lambda c: self._take_snapshot(c, workflow_id, now))

    def get_snapshot(self, workflow_id):
        workflow_id = _ident(workflow_id, 'workflow_id')

        def op(c):
            r = c.execute('SELECT snapshot_json FROM snapshots WHERE workflow_id=?', (workflow_id,)).fetchone()
            return None if r is None else json.loads(r['snapshot_json'])
        return self._read(op)

    def compact_events(self, workflow_id, *, before_seq, now=None):
        workflow_id = _ident(workflow_id, 'workflow_id')
        if isinstance(before_seq, bool) or not isinstance(before_seq, int):
            raise TypeError('before_seq must be an integer')
        if before_seq < 0:
            raise ValueError('before_seq must be non-negative')
        now = _now(now)

        def op(c):
            snap = self._take_snapshot(c, workflow_id, now)
            limit = min(before_seq, snap['through_seq'])
            deleted = c.execute('DELETE FROM events WHERE workflow_id=? AND seq<?', (workflow_id, limit)).rowcount
            self._wf_event(c, workflow_id, 'history_compacted', now, before_seq=before_seq, deleted=deleted)
            return deleted
        return self._run(op)

    def replay(self, workflow_id):
        workflow_id = _ident(workflow_id, 'workflow_id')

        def op(c):
            if self._wf_row(c, workflow_id) is None:
                raise InvalidTransition('unknown workflow')
            r = c.execute('SELECT snapshot_json FROM snapshots WHERE workflow_id=?', (workflow_id,)).fetchone()
            if r is None:
                through, wf, tasks = 0, None, {}
            else:
                snap = json.loads(r['snapshot_json'])
                through, wf, tasks = snap['through_seq'], snap['workflow'], dict(snap['tasks'])
            for e in c.execute('SELECT * FROM events WHERE workflow_id=? AND seq>? ORDER BY seq', (workflow_id, through)):
                through = e['seq']
                detail = json.loads(e['detail_json'])
                if isinstance(detail, dict):
                    if isinstance(detail.get('task'), dict):
                        tasks[detail['task']['key']] = detail['task']
                    if isinstance(detail.get('workflow'), dict):
                        wf = detail['workflow']
            return {'through_seq': through, 'workflow': wf, 'tasks': tasks}
        return self._read(op)

    # ------------------------------------------------------------------ queries
    def get_task(self, task_id):
        task_id = _ident(task_id, 'task_id')
        return self._read(lambda c: self._to_task(self._task_row(c, task_id)))

    def get_workflow(self, workflow_id):
        workflow_id = _ident(workflow_id, 'workflow_id')
        return self._read(lambda c: self._to_wf(self._wf_row(c, workflow_id)))

    def get_by_key(self, idempotency_key):
        key = _text(idempotency_key, 'idempotency_key')
        return self._read(lambda c: self._to_wf(c.execute('SELECT * FROM workflows WHERE idempotency_key=?', (key,)).fetchone()))

    def list_tasks(self, workflow_id, *, status=None):
        workflow_id = _ident(workflow_id, 'workflow_id')
        if status is not None and status not in TASK_STATUSES:
            raise ValueError('unknown task status')

        def op(c):
            if status is None:
                rows = c.execute('SELECT * FROM tasks WHERE workflow_id=? ORDER BY id', (workflow_id,))
            else:
                rows = c.execute('SELECT * FROM tasks WHERE workflow_id=? AND status=? ORDER BY id', (workflow_id, status))
            return [self._to_task(r) for r in rows]
        return self._read(op)

    def list_workflows(self, *, status=None):
        if status is not None and status not in WORKFLOW_STATUSES:
            raise ValueError('unknown workflow status')

        def op(c):
            if status is None:
                rows = c.execute('SELECT * FROM workflows ORDER BY id')
            else:
                rows = c.execute('SELECT * FROM workflows WHERE status=? ORDER BY id', (status,))
            return [self._to_wf(r) for r in rows]
        return self._read(op)

    def events(self, workflow_id, *, after=0):
        workflow_id = _ident(workflow_id, 'workflow_id')
        if isinstance(after, bool) or not isinstance(after, int) or after < 0:
            raise ValueError('after must be a non-negative integer')

        def op(c):
            rows = c.execute('SELECT * FROM events WHERE workflow_id=? AND seq>? ORDER BY seq', (workflow_id, after))
            return [Event(r['seq'], r['workflow_id'], r['task_id'], r['kind'], r['at'], json.loads(r['detail_json'])) for r in rows]
        return self._read(op)

    def close(self):
        with self._lock:
            self._closed = True
            self._close_connection()

    def __enter__(self):
        if self._closed:
            raise RuntimeError('engine is closed')
        return self

    def __exit__(self, *exc):
        self.close()

    # ------------------------------------------------------------------ legacy migration
    def _migrate_legacy(self, c) -> None:
        wfs = c.execute('SELECT * FROM wf ORDER BY id').fetchall()
        jobs = c.execute('SELECT * FROM job ORDER BY id').fetchall()
        logs = c.execute('SELECT * FROM log ORDER BY id').fetchall()
        by_wf: dict[int, list] = {}
        for j in jobs:
            by_wf.setdefault(j['wf_id'], []).append(j)
        wf_ids = {w['id'] for w in wfs}
        if set(by_wf) - wf_ids:
            raise ValueError('job references an unknown workflow')
        plan_wf = []
        plan_tasks = []
        for w in wfs:
            if w['state'] not in LEGACY_WF_STATUS:
                raise ValueError(f'unknown legacy workflow state {w["state"]!r}')
            rows = by_wf.get(w['id'], [])
            names = [j['name'] for j in rows]
            if any(not isinstance(n, str) or not n.strip() for n in names) or len(names) != len(set(names)):
                raise ValueError('legacy job names must be unique non-blank strings')
            states = {j['name']: j['state'] for j in rows}
            edges = {}
            for j in rows:
                deps = [d.strip() for d in (j['after'] or '').split(',') if d.strip()]
                if len(deps) != len(set(deps)) or j['name'] in deps or not set(deps) <= set(names):
                    raise ValueError(f'legacy job {j["name"]!r} has invalid dependencies')
                edges[j['name']] = sorted(deps)
            _check_acyclic(edges)
            plan_wf.append((w, _parse_legacy_time(w['created']), _parse_legacy_time(w['modified'])))
            for j in rows:
                body = json.loads(j['body'])
                if not isinstance(body, dict):
                    raise ValueError('legacy job body must be a JSON object')
                if j['state'] == 'pending':
                    status = 'queued' if all(states[d] == 'done' for d in edges[j['name']]) else 'blocked'
                elif j['state'] in LEGACY_JOB_STATUS:
                    status = LEGACY_JOB_STATUS[j['state']]
                else:
                    raise ValueError(f'unknown legacy job state {j["state"]!r}')
                result = None if j['output'] is None else json.loads(j['output'])
                lease = None if j['lease_expires'] is None else _parse_legacy_time(j['lease_expires'])
                if isinstance(j['urgency'], bool) or not isinstance(j['urgency'], int):
                    raise ValueError('legacy urgency must be an integer')
                if isinstance(j['max_retries'], bool) or not isinstance(j['max_retries'], int) or j['max_retries'] < 0:
                    raise ValueError('legacy max_retries must be a non-negative integer')
                if isinstance(j['tries'], bool) or not isinstance(j['tries'], int) or j['tries'] < 0:
                    raise ValueError('legacy tries must be a non-negative integer')
                if status == 'running' and (lease is None or not j['owner']):
                    raise ValueError('a leased legacy job needs lease_expires and owner')
                plan_tasks.append({
                    'id': j['id'], 'workflow_id': w['id'], 'task_key': j['name'],
                    'name': j['label'] if j['label'] else j['name'], 'payload_json': _dumps(body, 'payload'),
                    'status': status, 'priority': -j['urgency'], 'attempts': j['tries'],
                    'max_attempts': j['max_retries'] + 1, 'available_at': _parse_legacy_time(j['not_before']),
                    'lease_until': lease if status == 'running' else None,
                    'worker_id': j['owner'] if status == 'running' else None,
                    'result_json': None if result is None else _dumps(result, 'result'),
                    'error': j['failure'], 'fencing_token': j['tries'],
                    'created_at': _parse_legacy_time(j['created']), 'updated_at': _parse_legacy_time(j['modified']),
                    'deps': edges[j['name']],
                })
        if any(lg['wf_id'] not in wf_ids for lg in logs):
            raise ValueError('legacy log references an unknown workflow')
        log_plan = [(lg['id'], lg['wf_id'], lg['job_id'], _parse_legacy_time(lg['at']), lg['what'], lg['note']) for lg in logs]
        for statement in SCHEMA.split(';'):
            if statement.strip():
                c.execute(statement)
        c.execute("INSERT INTO meta(key,value) VALUES('claim_counter',0)")
        for w, created, modified in plan_wf:
            c.execute('INSERT INTO workflows(id,name,idempotency_key,definition_json,status,tenant_id,migrated,created_at,updated_at) '
                      "VALUES(?,?,?,?,?,'default',1,?,?)",
                      (w['id'], w['title'], w['dedupe_key'], _dumps({'migrated': True}, 'definition'),
                       LEGACY_WF_STATUS[w['state']], created, modified))
        for t in plan_tasks:
            c.execute('INSERT INTO tasks(id,workflow_id,task_key,name,payload_json,status,priority,attempts,max_attempts,'
                      'available_at,lease_until,worker_id,result_json,error,fencing_token,queue_name,tenant_id,'
                      'created_at,updated_at) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,\'default\',\'default\',?,?)',
                      (t['id'], t['workflow_id'], t['task_key'], t['name'], t['payload_json'], t['status'], t['priority'],
                       t['attempts'], t['max_attempts'], t['available_at'], t['lease_until'], t['worker_id'],
                       t['result_json'], t['error'], t['fencing_token'], t['created_at'], t['updated_at']))
            for dep in t['deps']:
                c.execute('INSERT INTO dependencies(workflow_id,task_key,depends_on) VALUES(?,?,?)',
                          (t['workflow_id'], t['task_key'], dep))
            if t['status'] == 'running':
                c.execute('INSERT INTO task_claims(task_id,attempt,worker_id) VALUES(?,?,?)',
                          (t['id'], t['attempts'], t['worker_id']))
        for seq, wid, jid, at, what, note in log_plan:
            c.execute('INSERT INTO events(seq,workflow_id,task_id,kind,at,detail_json) VALUES(?,?,?,?,?,?)',
                      (seq, wid, jid, 'legacy_event', at, _dumps({'what': what, 'note': note}, 'legacy detail')))
        for w, created, modified in plan_wf:
            self._wf_event(c, w['id'], 'workflow_migrated', modified)
            for t in plan_tasks:
                if t['workflow_id'] == w['id']:
                    seq = self._task_event(c, t['id'], 'task_migrated', t['updated_at'])
                    if t['status'] == 'succeeded':
                        c.execute('UPDATE tasks SET succeeded_seq=? WHERE id=?', (seq, t['id']))
        c.execute('DROP TABLE log')
        c.execute('DROP TABLE job')
        c.execute('DROP TABLE wf')
        c.execute(f'PRAGMA user_version={SCHEMA_VERSION}')
