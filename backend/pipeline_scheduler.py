"""Stage 2: Resource-Lane Pipeline Scheduler (GPU / CPU / API parallel execution with SQLite WAL persistence).

Eliminates serial GPU<->CPU<->API waits by dispatching tasks across three concurrent lanes:
  - GPU lane : ComfyUI jobs (Z-Image T2I/img2img + MiniMax H3 video), keeping GPU_INFLIGHT>=2 queued
               and batching same model_family jobs (with anti-starvation cap) to minimize model swaps.
  - CPU lane : Critic QA, frame extraction, keyframe compositing, FFmpeg mastering/assembly.
  - API lane : DeepSeek storyboard drafting & attribution rewriting, Edge-TTS voiceovers.
"""
import json
import os
import sqlite3
import threading
import time
import traceback
from contextlib import closing
from dataclasses import dataclass, field
from datetime import datetime, timezone
from enum import Enum


class Lane(str, Enum):
    GPU = 'gpu'
    CPU = 'cpu'
    API = 'api'


class RetryableTaskError(RuntimeError):
    """Transient error (network hiccup, temporary ComfyUI unavailability) eligible for auto-retry."""


class HitlBlockedSignal(Exception):
    """Raised by a handler to mark a task as blocked_hitl without failing unrelated passages."""


@dataclass
class Task:
    id: str
    kind: str
    lane: Lane
    priority: tuple = (0, 0, 0, 0)
    deps: list = field(default_factory=list)
    payload: dict = field(default_factory=dict)
    model_family: str = ''          # GPU batching hint: 'zimage' | 'h3' | 'repair'
    status: str = 'pending'         # pending|ready|running|done|failed|blocked_hitl
    attempts: int = 0
    error: str = ''
    result: object = None


def _is_retryable_exception(exc):
    if isinstance(exc, (RetryableTaskError, TimeoutError, ConnectionError)):
        return True
    msg = str(exc).lower()
    return any(tok in msg for tok in (
        '无法连接', 'timed out', 'timeout', 'connection reset', 'temporarily unavailable',
        'http 429', 'http 502', 'http 503', 'http 504', 'broken pipe',
    ))


class PipelineScheduler:
    """DAG-aware multi-lane task scheduler persisted in SQLite WAL."""

    def __init__(
        self,
        connect=None,
        *,
        gpu_inflight=None,
        cpu_workers=None,
        api_workers=None,
        max_attempts=None,
        batch_max_skip=None,
    ):
        self._connect_fn = connect
        self._mem_conn = None
        if self._connect_fn is None:
            self._mem_conn = sqlite3.connect(':memory:', check_same_thread=False)
            self._mem_conn.row_factory = sqlite3.Row

        nproc = os.cpu_count() or 4
        self.gpu_inflight = max(1, int(gpu_inflight if gpu_inflight is not None else os.environ.get('GPU_INFLIGHT', '2')))
        self.cpu_workers = max(1, int(cpu_workers if cpu_workers is not None else os.environ.get('CPU_WORKERS', str(max(2, nproc - 2)))))
        self.api_workers = max(1, int(api_workers if api_workers is not None else os.environ.get('API_WORKERS', '4')))
        self.max_attempts = max(1, int(max_attempts if max_attempts is not None else os.environ.get('TASK_MAX_ATTEMPTS', '3')))
        self.batch_max_skip = max(1, int(batch_max_skip if batch_max_skip is not None else os.environ.get('GPU_BATCH_MAX_SKIP', '3')))

        # Prevent BLAS/OMP oversubscription across CPU workers
        omp = str(max(1, nproc // max(1, self.cpu_workers)))
        for env_key in ('OMP_NUM_THREADS', 'OPENBLAS_NUM_THREADS', 'MKL_NUM_THREADS'):
            os.environ.setdefault(env_key, omp)
        self.ffmpeg_threads = max(1, int(omp))

        self._lock = threading.RLock()
        self._cond = threading.Condition(self._lock)
        self._tasks: dict[str, Task] = {}
        self._task_fns: dict[str, object] = {}
        self._task_on_done: dict[str, object] = {}
        self._task_on_fail: dict[str, object] = {}
        self._handlers: dict[str, object] = {}
        self._gpu_skip_counts: dict[str, int] = {}
        self._last_gpu_family: str = ''
        self._stop = False
        self._threads: list[threading.Thread] = []

        self._init_db()
        self._recover_from_db()
        self._start_workers()

    @staticmethod
    def _now():
        return datetime.now(timezone.utc).isoformat()

    def _db_exec(self, fn):
        if self._connect_fn is not None:
            with closing(self._connect_fn()) as db:
                res = fn(db)
                db.commit()
                return res
        res = fn(self._mem_conn)
        self._mem_conn.commit()
        return res

    def _init_db(self):
        def _create(db):
            db.execute(
                '''CREATE TABLE IF NOT EXISTS pipeline_tasks (
                    id TEXT PRIMARY KEY,
                    kind TEXT NOT NULL,
                    lane TEXT NOT NULL,
                    priority_json TEXT NOT NULL,
                    deps_json TEXT NOT NULL,
                    payload_json TEXT NOT NULL,
                    model_family TEXT NOT NULL DEFAULT '',
                    status TEXT NOT NULL,
                    attempts INTEGER NOT NULL DEFAULT 0,
                    error TEXT NOT NULL DEFAULT '',
                    updated_at TEXT NOT NULL
                )'''
            )
            db.execute('CREATE INDEX IF NOT EXISTS idx_pipeline_tasks_lane_status ON pipeline_tasks(lane, status)')
        self._db_exec(_create)

    def _persist_task(self, task: Task):
        def _upsert(db):
            db.execute(
                '''INSERT INTO pipeline_tasks
                   (id, kind, lane, priority_json, deps_json, payload_json, model_family, status, attempts, error, updated_at)
                   VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                   ON CONFLICT(id) DO UPDATE SET
                     kind=excluded.kind,
                     lane=excluded.lane,
                     priority_json=excluded.priority_json,
                     deps_json=excluded.deps_json,
                     payload_json=excluded.payload_json,
                     model_family=excluded.model_family,
                     status=excluded.status,
                     attempts=excluded.attempts,
                     error=excluded.error,
                     updated_at=excluded.updated_at''',
                (
                    task.id,
                    task.kind,
                    task.lane.value if isinstance(task.lane, Lane) else str(task.lane),
                    json.dumps(list(task.priority)),
                    json.dumps(list(task.deps)),
                    json.dumps(task.payload, ensure_ascii=False, default=str),
                    task.model_family or '',
                    task.status,
                    int(task.attempts),
                    str(task.error or '')[:1000],
                    self._now(),
                ),
            )
        self._db_exec(_upsert)

    def _recover_from_db(self):
        def _load(db):
            return db.execute('SELECT * FROM pipeline_tasks').fetchall()
        rows = self._db_exec(_load)
        with self._lock:
            for row in rows:
                status = row['status']
                if status == 'running':
                    status = 'ready'
                task = Task(
                    id=row['id'],
                    kind=row['kind'],
                    lane=Lane(row['lane']),
                    priority=tuple(json.loads(row['priority_json'])),
                    deps=list(json.loads(row['deps_json'])),
                    payload=json.loads(row['payload_json']),
                    model_family=row['model_family'] or '',
                    status=status,
                    attempts=int(row['attempts']),
                    error=row['error'] or '',
                )
                self._tasks[task.id] = task
                if row['status'] == 'running':
                    self._persist_task(task)
            self._promote_pending_locked()

    def register_handler(self, kind: str, fn):
        with self._lock:
            self._handlers[kind] = fn
            self._cond.notify_all()

    def _deps_satisfied_locked(self, task: Task):
        for dep_id in task.deps:
            dep = self._tasks.get(dep_id)
            if dep is None or dep.status != 'done':
                return False
        return True

    def _promote_pending_locked(self):
        promoted = False
        for task in self._tasks.values():
            if task.status == 'pending' and self._deps_satisfied_locked(task):
                task.status = 'ready'
                self._persist_task(task)
                promoted = True
        if promoted:
            self._cond.notify_all()

    def submit(self, task: Task, *, fn=None, on_done=None, on_fail=None, replace=False):
        """Submit a task to the scheduler; returns the registered Task object."""
        with self._lock:
            existing = self._tasks.get(task.id)
            if existing is not None and not replace:
                if fn is not None:
                    self._task_fns[task.id] = fn
                if on_done is not None:
                    self._task_on_done[task.id] = on_done
                if on_fail is not None:
                    self._task_on_fail[task.id] = on_fail
                # If recovered from DB as ready/pending, wake workers now that handler is attached
                self._promote_pending_locked()
                self._cond.notify_all()
                return existing

            if isinstance(task.lane, str):
                task.lane = Lane(task.lane)
            task.status = 'ready' if self._deps_satisfied_locked(task) else 'pending'
            self._tasks[task.id] = task
            if fn is not None:
                self._task_fns[task.id] = fn
            if on_done is not None:
                self._task_on_done[task.id] = on_done
            if on_fail is not None:
                self._task_on_fail[task.id] = on_fail
            self._persist_task(task)
            self._cond.notify_all()
            return task

    def submit_many(self, tasks):
        with self._lock:
            for item in tasks:
                if isinstance(item, tuple):
                    t, fn = item
                    self.submit(t, fn=fn)
                else:
                    self.submit(item)

    def get(self, task_id: str):
        with self._lock:
            return self._tasks.get(task_id)

    def on_done(self, task_id: str, result=None):
        with self._lock:
            task = self._tasks.get(task_id)
            if task is None:
                return
            task.status = 'done'
            task.result = result
            task.error = ''
            self._gpu_skip_counts.pop(task_id, None)
            self._persist_task(task)
            cb = self._task_on_done.get(task_id)
            self._promote_pending_locked()
            self._cond.notify_all()
        if cb is not None:
            try:
                cb(task, result)
            except Exception:
                traceback.print_exc()

    def mark_blocked_hitl(self, task_id: str, reason: str = ''):
        with self._lock:
            task = self._tasks.get(task_id)
            if task is None:
                return
            task.status = 'blocked_hitl'
            task.error = reason
            self._persist_task(task)
            self._cond.notify_all()

    def resolve_hitl(self, task_id: str, result=None):
        """Release a HITL-blocked task as done and unblock its downstream dependents."""
        with self._lock:
            task = self._tasks.get(task_id)
            if task is None:
                return False
            if task.status != 'blocked_hitl':
                return False
            task.status = 'done'
            task.result = result
            task.error = ''
            self._persist_task(task)
            self._promote_pending_locked()
            self._cond.notify_all()
            return True

    def wait(self, predicate, timeout=None):
        """Block via Condition until predicate(scheduler) returns truthy or timeout expires."""
        deadline = (time.monotonic() + timeout) if timeout is not None else None
        with self._cond:
            while True:
                if predicate(self):
                    return True
                if self._stop:
                    return bool(predicate(self))
                if deadline is not None:
                    rem = deadline - time.monotonic()
                    if rem <= 0:
                        return False
                    self._cond.wait(timeout=min(rem, 0.5))
                else:
                    self._cond.wait(timeout=0.5)

    def snapshot(self):
        with self._lock:
            lanes = {}
            for lane in (Lane.GPU, Lane.CPU, Lane.API):
                lane_tasks = [t for t in self._tasks.values() if t.lane == lane]
                lanes[lane.value] = {
                    'pending': sum(1 for t in lane_tasks if t.status == 'pending'),
                    'ready': sum(1 for t in lane_tasks if t.status == 'ready'),
                    'running': sum(1 for t in lane_tasks if t.status == 'running'),
                    'done': sum(1 for t in lane_tasks if t.status == 'done'),
                    'failed': sum(1 for t in lane_tasks if t.status == 'failed'),
                    'blockedHitl': sum(1 for t in lane_tasks if t.status == 'blocked_hitl'),
                    'activeTasks': [
                        {'id': t.id, 'kind': t.kind, 'modelFamily': t.model_family}
                        for t in lane_tasks if t.status == 'running'
                    ],
                }
            return {
                'lanes': lanes,
                'config': {
                    'gpuInflight': self.gpu_inflight,
                    'cpuWorkers': self.cpu_workers,
                    'apiWorkers': self.api_workers,
                    'lastGpuFamily': self._last_gpu_family,
                },
                'totalTasks': len(self._tasks),
            }

    def _has_executable_handler_locked(self, task: Task):
        return (task.id in self._task_fns) or (task.kind in self._handlers)

    def _pick_next_locked(self, lane: Lane):
        ready = [
            t for t in self._tasks.values()
            if t.lane == lane and t.status == 'ready' and self._has_executable_handler_locked(t)
        ]
        if not ready:
            return None
        ready.sort(key=lambda t: (t.priority, t.id))
        if lane == Lane.GPU and self._last_gpu_family and len(ready) > 1:
            top = ready[0]
            if top.model_family != self._last_gpu_family:
                skips = self._gpu_skip_counts.get(top.id, 0)
                if skips < self.batch_max_skip:
                    for cand in ready[1:]:
                        if cand.model_family == self._last_gpu_family:
                            self._gpu_skip_counts[top.id] = skips + 1
                            return cand
        chosen = ready[0]
        if lane == Lane.GPU:
            self._gpu_skip_counts.pop(chosen.id, None)
            if chosen.model_family:
                self._last_gpu_family = chosen.model_family
        return chosen

    def _worker_loop(self, lane: Lane):
        while True:
            with self._cond:
                while not self._stop:
                    task = self._pick_next_locked(lane)
                    if task is not None:
                        task.status = 'running'
                        task.attempts += 1
                        self._persist_task(task)
                        fn = self._task_fns.get(task.id) or self._handlers.get(task.kind)
                        self._cond.notify_all()
                        break
                    self._cond.wait(timeout=0.25)
                if self._stop:
                    return

            try:
                result = fn(task)
            except HitlBlockedSignal as sig:
                self.mark_blocked_hitl(task.id, str(sig))
            except Exception as exc:
                retryable = _is_retryable_exception(exc) and task.attempts < self.max_attempts
                if retryable:
                    backoff = min(8.0, 0.5 * (2 ** (task.attempts - 1))) if lane == Lane.API else 0.5
                    time.sleep(backoff)
                    with self._lock:
                        task.status = 'ready'
                        task.error = str(exc)[:500]
                        self._persist_task(task)
                        self._cond.notify_all()
                else:
                    with self._lock:
                        task.status = 'failed'
                        task.error = str(exc)[:1000]
                        self._persist_task(task)
                        fail_cb = self._task_on_fail.get(task.id)
                        self._cond.notify_all()
                    if fail_cb is not None:
                        try:
                            fail_cb(task, exc)
                        except Exception:
                            traceback.print_exc()
            else:
                self.on_done(task.id, result)

    def _start_workers(self):
        counts = (
            (Lane.GPU, self.gpu_inflight),
            (Lane.CPU, self.cpu_workers),
            (Lane.API, self.api_workers),
        )
        for lane, n in counts:
            for i in range(n):
                t = threading.Thread(
                    target=self._worker_loop,
                    args=(lane,),
                    name=f'sched-{lane.value}-{i}',
                    daemon=True,
                )
                t.start()
                self._threads.append(t)

    def shutdown(self, wait=True):
        with self._cond:
            self._stop = True
            self._cond.notify_all()
        if wait:
            for t in self._threads:
                t.join(timeout=2.0)
        if self._mem_conn is not None:
            try:
                self._mem_conn.close()
            except Exception:
                pass
            self._mem_conn = None
