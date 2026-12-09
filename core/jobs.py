"""Durable configurable-worker FIFO transcription queue (stdlib SQLite).

Only job metadata is stored, never NAS credentials or transcript text. The
database is created on first submission, not by read-only health/report calls.
Interrupted jobs return to the queue on process startup. Cache checks in the
runner avoid retranscribing a job that finished just before a process exit.
"""
from datetime import datetime, timezone
import json
from pathlib import Path
import sqlite3
import threading
import time
import uuid
from contextlib import contextmanager

ACTIVE = ('queued', 'processing', 'remote_wait')


class JobDeferred(Exception):
    """Remote task still exists; retry polling, never blindly recompute locally."""
    pass


class ComputeBusy(Exception):
    pass


def job_key(item):
    if item['type'] == 'compute':
        return json.dumps(['compute', item['request_id']])
    return json.dumps(['nas', int(item['nas_idx']), item['path']] if item['type'] == 'nas'
                      else ['local', item['name']], ensure_ascii=False)


def now():
    return datetime.now(timezone.utc).isoformat(timespec='seconds')


class JobQueue:
    def __init__(self, path, runner, workers=lambda: 1, admission=None, release=None):
        self.path = Path(path)
        self.runner = runner
        self.lock = threading.RLock()
        self.wakeup = threading.Event()
        self.stopping = threading.Event()
        self.thread = None
        self.workers = workers
        self.threads = []
        self.admission = admission
        self.release = release

    @contextmanager
    def _connect(self):
        self.path.parent.mkdir(parents=True, exist_ok=True)
        connection = sqlite3.connect(self.path, timeout=10)
        connection.row_factory = sqlite3.Row
        connection.execute('''CREATE TABLE IF NOT EXISTS jobs (
            sequence INTEGER PRIMARY KEY AUTOINCREMENT, id TEXT UNIQUE NOT NULL,
            identity TEXT NOT NULL, item TEXT NOT NULL, options TEXT NOT NULL,
            status TEXT NOT NULL, stage TEXT NOT NULL, submitted TEXT NOT NULL,
            started TEXT, finished TEXT, elapsed REAL DEFAULT 0,
            sentence_count INTEGER DEFAULT 0, message TEXT DEFAULT '')''')
        columns = {r['name'] for r in connection.execute('PRAGMA table_info(jobs)')}
        for name, definition in [('state', "TEXT DEFAULT '{}'"), ('next_attempt', 'REAL DEFAULT 0')]:
            if name not in columns:
                connection.execute(f'ALTER TABLE jobs ADD COLUMN {name} {definition}')
        try:
            with connection:
                yield connection
        finally:
            connection.close()

    def submit(self, items, options=None, start=True):
        ids = []
        duplicate = 0
        with self.lock, self._connect() as connection:
            for item in items:
                key = job_key(item)
                existing = connection.execute("SELECT id FROM jobs WHERE identity=? AND status IN ('queued','processing','remote_wait')", (key,)).fetchone()
                if existing:
                    ids.append(existing['id'])
                    duplicate += 1
                    continue
                identifier = uuid.uuid4().hex
                connection.execute('''INSERT INTO jobs
                    (id,identity,item,options,status,stage,submitted) VALUES (?,?,?,?,?,?,?)''',
                    (identifier, key, json.dumps(item, ensure_ascii=False), json.dumps(options or {}),
                     'queued', '等待处理', now()))
                ids.append(identifier)
        if start:
            self.start()
        self.wakeup.set()
        return {'job_ids': ids, 'submitted': len(ids) - duplicate, 'duplicates': duplicate}

    def start(self):
        with self.lock:
            running = [t for t in self.threads if t.is_alive()]
            if running:
                for i in range(len(running), self.workers()):
                    t = threading.Thread(target=self._worker, name=f'listener-transcriptions-{i}', daemon=True)
                    self.threads.append(t); t.start()
                return
            if not self.path.exists():
                return
            with self._connect() as connection:
                connection.execute("UPDATE jobs SET status='queued',stage='服务重启，等待继续',started=NULL WHERE status='processing'")
            self.stopping.clear()
            self.threads = [threading.Thread(target=self._worker, name=f'listener-transcriptions-{i}', daemon=True)
                            for i in range(self.workers())]
            self.thread = self.threads[0]
            for t in self.threads:
                t.start()

    def stop(self, timeout=5):
        self.stopping.set()
        self.wakeup.set()
        deadline=time.monotonic()+timeout
        for t in self.threads:
            t.join(max(0,deadline-time.monotonic()))

    def _worker(self):
        while not self.stopping.is_set():
            if not self.process_one():
                self.wakeup.wait(2)
                self.wakeup.clear()

    def process_one(self):
        with self.lock:
            if not self.path.exists():
                return False
            with self._connect() as connection:
                rows = connection.execute("SELECT * FROM jobs WHERE status IN ('queued','remote_wait') AND next_attempt<=? ORDER BY sequence", (time.time(),)).fetchall()
                row = None
                reserved = False
                for candidate in rows:
                    admitted = self.admission(dict(candidate)) if self.admission else False
                    if admitted is None:
                        continue  # Busy local compute: do not claim or churn DB.
                    row, reserved = candidate, admitted
                    break
                if row is None:
                    return False
                try:
                    connection.execute("UPDATE jobs SET status='processing',stage='准备处理',started=COALESCE(started,?),finished=NULL WHERE id=?", (now(), row['id']))
                except Exception:
                    if reserved and self.release:self.release()
                    raise
        started = time.monotonic()
        elapsed_before = row['elapsed'] or 0

        def progress(stage):
            with self.lock, self._connect() as connection:
                connection.execute('UPDATE jobs SET stage=?,elapsed=? WHERE id=?', (stage, elapsed_before + time.monotonic() - started, row['id']))

        state = json.loads(row['state'] or '{}')
        def update(**changes):
            state.update(changes)
            with self.lock, self._connect() as connection:
                connection.execute('UPDATE jobs SET state=? WHERE id=?', (json.dumps(state), row['id']))
        progress.state = state
        progress.update = update
        progress.job_id = row['id']
        progress.resource_reserved = reserved

        try:
            count = self.runner(json.loads(row['item']), json.loads(row['options']), progress)
            status, stage, message = 'done', '处理完成', ''
        except JobDeferred as exc:
            with self.lock, self._connect() as connection:
                connection.execute("UPDATE jobs SET status='remote_wait',stage=?,next_attempt=?,elapsed=? WHERE id=?",
                                   (str(exc)[:500], time.time()+3, elapsed_before+time.monotonic()-started, row['id']))
            return True
        except ComputeBusy:
            with self.lock, self._connect() as connection:
                connection.execute("UPDATE jobs SET status='queued',stage='等待本机计算空位',next_attempt=?,started=NULL WHERE id=?",
                                   (time.time()+1,row['id']))
            return True
        except Exception as exc:
            status, stage, message = 'error', '处理失败', str(exc)[:2000]
            count = 0
        finally:
            if reserved and self.release:
                self.release()
        with self.lock, self._connect() as connection:
            connection.execute('''UPDATE jobs SET status=?,stage=?,message=?,sentence_count=?,finished=?,elapsed=? WHERE id=?''',
                               (status, stage, message, count or 0, now(), elapsed_before+time.monotonic() - started, row['id']))
        return True

    def get_active(self, item):
        with self.lock:
            if not self.path.exists():
                return None
            with self._connect() as connection:
                row = connection.execute("SELECT * FROM jobs WHERE identity=? AND status IN ('queued','processing','remote_wait') ORDER BY sequence LIMIT 1", (job_key(item),)).fetchone()
                return self._public(row) if row else None

    def latest(self, item):
        with self.lock:
            if not self.path.exists():
                return None
            with self._connect() as connection:
                row = connection.execute('SELECT * FROM jobs WHERE identity=? ORDER BY sequence DESC LIMIT 1', (job_key(item),)).fetchone()
                return self._public(row) if row else None

    @staticmethod
    def _public(row):
        item = json.loads(row['item'])
        item.pop('nas_fingerprint', None)
        state = json.loads(row['state'] or '{}')
        options = json.loads(row['options'])
        return {**item, **{k: row[k] for k in ('id', 'status', 'stage', 'submitted', 'started', 'finished', 'elapsed', 'sentence_count', 'message')},
                'execution': options.get('execution', {}).get('mode', 'local'),
                'execution_actual': state.get('actual', ''), 'execution_node': state.get('node_name', ''),
                'remote_job_id': state.get('remote_id', '')}

    def report(self, status='all', offset=0, limit=25):
        empty = {'jobs': [], 'active': [], 'counts': {s: 0 for s in ('queued', 'processing', 'remote_wait', 'done', 'error', 'cancelled')}, 'total': 0}
        with self.lock:
            if not self.path.exists():
                return empty
            with self._connect() as connection:
                counts = {**empty['counts'], **{row['status']: row['n'] for row in connection.execute('SELECT status,COUNT(*) n FROM jobs GROUP BY status')}}
                active_rows = connection.execute("SELECT * FROM jobs WHERE status IN ('queued','processing','remote_wait') ORDER BY sequence").fetchall()
                active = []
                position = 0
                for row in active_rows:
                    job = self._public(row)
                    if row['status'] == 'queued':
                        position += 1
                    job['position'] = position if row['status'] == 'queued' else 0
                    if row['started']:
                        job['elapsed'] = max(job['elapsed'], (datetime.now(timezone.utc) - datetime.fromisoformat(row['started'])).total_seconds())
                    active.append(job)
                where = '' if status == 'all' else ' WHERE status=?'
                args = () if status == 'all' else (status,)
                total = connection.execute('SELECT COUNT(*) FROM jobs' + where, args).fetchone()[0]
                rows = connection.execute('SELECT * FROM jobs' + where + " ORDER BY CASE WHEN status='processing' THEN 0 WHEN status='queued' THEN 1 ELSE 2 END, CASE WHEN status IN ('queued','processing') THEN sequence ELSE -sequence END LIMIT ? OFFSET ?", (*args, limit, offset)).fetchall()
                by_id = {j['id']: j for j in active}
                return {'jobs': [by_id.get(row['id'], self._public(row)) for row in rows], 'active': active, 'counts': counts, 'total': total}

    def cancel(self, identifier):
        with self.lock:
            if not self.path.exists():
                raise LookupError('任务不存在')
            with self._connect() as connection:
                row = connection.execute('SELECT status FROM jobs WHERE id=?', (identifier,)).fetchone()
                if not row:
                    raise LookupError('任务不存在')
                if row['status'] not in ('queued', 'remote_wait'):
                    raise ValueError('只能取消等待中的任务；正在转录的任务不能安全中断')
                connection.execute("UPDATE jobs SET status='cancelled',stage='已取消',finished=? WHERE id=?", (now(), identifier))

    def delete(self, identifier):
        """Remove a waiting/history row atomically with worker claiming.

        Never delete a processing row: the worker needs it to persist results.
        This operates only on SQLite metadata, not audio or transcript files.
        """
        with self.lock:
            if not self.path.exists():
                raise LookupError('任务不存在')
            with self._connect() as connection:
                row = connection.execute('SELECT status FROM jobs WHERE id=?', (identifier,)).fetchone()
                if not row:
                    raise LookupError('任务不存在')
                if row['status'] == 'processing':
                    raise ValueError('正在处理的任务不能删除，请等待完成后再删除记录')
                connection.execute('DELETE FROM jobs WHERE id=?', (identifier,))

    def retry(self, identifier):
        with self.lock:
            if not self.path.exists():
                raise LookupError('任务不存在')
            with self._connect() as connection:
                row = connection.execute('SELECT * FROM jobs WHERE id=?', (identifier,)).fetchone()
                if not row:
                    raise LookupError('任务不存在')
                if row['status'] not in ('error', 'cancelled'):
                    raise ValueError('只能重试失败或已取消的任务')
                item, options = json.loads(row['item']), json.loads(row['options'])
        return self.submit([item], options)

    def clear_finished(self):
        with self.lock:
            if not self.path.exists():
                return 0
            with self._connect() as connection:
                return connection.execute("DELETE FROM jobs WHERE status NOT IN ('queued','processing','remote_wait')").rowcount

    def get(self, identifier):
        with self.lock:
            if not self.path.exists():
                raise LookupError('任务不存在')
            with self._connect() as c:
                row = c.execute('SELECT * FROM jobs WHERE id=?', (identifier,)).fetchone()
                if not row:
                    raise LookupError('任务不存在')
                return dict(row)

    def selection(self, status='all', limit=5000):
        with self.lock:
            if not self.path.exists():
                return []
            with self._connect() as c:
                where, args = ('', ()) if status == 'all' else (' WHERE status=?', (status,))
                rows = c.execute('SELECT id FROM jobs'+where+' ORDER BY sequence LIMIT ?', (*args, limit+1)).fetchall()
                if len(rows) > limit:
                    raise ValueError('筛选任务超过5000项，请缩小范围')
                return [r['id'] for r in rows]