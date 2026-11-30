"""Stage 2 unit tests: Resource-Lane PipelineScheduler overlap, continue-chain ordering, crash recovery & HITL isolation."""
import sqlite3
import sys
import tempfile
import threading
import time
import unittest
from contextlib import closing
from pathlib import Path

BACKEND_DIR = Path(__file__).resolve().parent.parent
if str(BACKEND_DIR) not in sys.path:
    sys.path.insert(0, str(BACKEND_DIR))

from pipeline_scheduler import HitlBlockedSignal, Lane, PipelineScheduler, Task


def _make_connect(db_path: Path):
    def _connect():
        conn = sqlite3.connect(db_path)
        conn.row_factory = sqlite3.Row
        conn.execute('PRAGMA journal_mode=WAL')
        return conn
    return _connect


class PipelineSchedulerTests(unittest.TestCase):
    def test_parallel_gpu_cpu_overlap_and_continue_chain_order(self):
        """8 shots (2 continue chains: 1->2 and 5->6): GPU and CPU overlap, continue uses post-QA tail frame."""
        with tempfile.TemporaryDirectory() as tmp:
            connect = _make_connect(Path(tmp) / 'sched.db')
            sched = PipelineScheduler(connect, gpu_inflight=2, cpu_workers=4, api_workers=2)
            try:
                events = []
                ev_lock = threading.Lock()
                gpu_time = 0.08
                cpu_time = 0.08

                def rec(name):
                    with ev_lock:
                        events.append((name, time.monotonic()))

                continue_prev = {2: 1, 6: 5}
                tail_ids = {}
                for i in range(1, 9):
                    r_id = f'shot{i}:render'
                    q_id = f'shot{i}:qa'
                    t_id = f'shot{i}:tail'
                    tail_ids[i] = t_id
                    deps = [tail_ids[continue_prev[i]]] if i in continue_prev else []

                    sched.submit(
                        Task(id=r_id, kind='render', lane=Lane.GPU, priority=(1, 1, i, 0), deps=deps, model_family='h3'),
                        fn=lambda _t, idx=i: (time.sleep(gpu_time), rec(f'render-{idx}'))[1],
                    )
                    sched.submit(
                        Task(id=q_id, kind='qa', lane=Lane.CPU, priority=(1, 1, i, -1), deps=[r_id]),
                        fn=lambda _t, idx=i: (time.sleep(cpu_time), rec(f'qa-{idx}'))[1],
                    )
                    sched.submit(
                        Task(id=t_id, kind='tail_frame', lane=Lane.CPU, priority=(1, 1, i, -2), deps=[q_id]),
                        fn=lambda _t, idx=i: rec(f'tail-{idx}'),
                    )

                t0 = time.monotonic()
                ok = sched.wait(lambda s: all(s.get(f'shot{i}:tail').status == 'done' for i in range(1, 9)), timeout=10)
                elapsed = time.monotonic() - t0
                self.assertTrue(ok)

                # Serial would be 8*(0.08+0.08) = 1.28s; parallel overlap must be significantly faster
                serial_est = 8 * (gpu_time + cpu_time)
                self.assertLess(elapsed, serial_est * 0.72, f'Expected overlap speedup, got {elapsed:.3f}s vs serial {serial_est:.3f}s')

                order = [name for name, _ in events]
                # Continue chain ordering: render-2 must start after tail-1 (which is after qa-1)
                self.assertLess(order.index('qa-1'), order.index('tail-1'))
                self.assertLess(order.index('tail-1'), order.index('render-2'))
                self.assertLess(order.index('qa-5'), order.index('tail-5'))
                self.assertLess(order.index('tail-5'), order.index('render-6'))
            finally:
                sched.shutdown()

    def test_crash_recovery_resumes_running_without_rerunning_done(self):
        with tempfile.TemporaryDirectory() as tmp:
            db_path = Path(tmp) / 'recover.db'
            connect = _make_connect(db_path)

            # Seed DB directly as if process crashed mid-flight: task A done, task B running, task C pending on B
            s1 = PipelineScheduler(connect, gpu_inflight=1, cpu_workers=1, api_workers=1)
            s1.submit(Task(id='A', kind='noop', lane=Lane.GPU, priority=(1, 0, 0, 0)), fn=lambda _t: 'ok')
            self.assertTrue(s1.wait(lambda s: s.get('A').status == 'done', timeout=3))
            s1.shutdown()

            with closing(connect()) as db:
                db.execute(
                    "INSERT INTO pipeline_tasks VALUES ('B','work','gpu','[1,1,0,0]','[\"A\"]','{}','h3','running',1,'','2026-01-01')"
                )
                db.execute(
                    "INSERT INTO pipeline_tasks VALUES ('C','work','cpu','[1,2,0,0]','[\"B\"]','{}','','pending',0,'','2026-01-01')"
                )
                db.commit()

            ran = []
            s2 = PipelineScheduler(connect, gpu_inflight=1, cpu_workers=2, api_workers=1)
            try:
                s2.register_handler('noop', lambda t: ran.append(t.id))
                s2.register_handler('work', lambda t: ran.append(t.id))
                self.assertTrue(s2.wait(lambda s: s.get('C').status == 'done', timeout=5))
                self.assertNotIn('A', ran)  # Already done -> never re-run
                self.assertEqual(ran, ['B', 'C'])
            finally:
                s2.shutdown()

    def test_hitl_blocks_only_own_passage_not_others(self):
        with tempfile.TemporaryDirectory() as tmp:
            connect = _make_connect(Path(tmp) / 'hitl.db')
            sched = PipelineScheduler(connect, gpu_inflight=2, cpu_workers=2, api_workers=1)
            try:
                def _hitl(_t):
                    raise HitlBlockedSignal('needs human review')

                sched.submit(Task(id='p1:shot1:qa', kind='qa', lane=Lane.CPU, priority=(1, 1, 1, 0)), fn=_hitl)
                sched.submit(Task(id='p1:assemble', kind='assemble', lane=Lane.CPU, priority=(1, 1, 9, 0), deps=['p1:shot1:qa']), fn=lambda _t: 'p1_done')
                sched.submit(Task(id='p2:shot1:qa', kind='qa', lane=Lane.CPU, priority=(1, 2, 1, 0)), fn=lambda _t: 'ok')
                sched.submit(Task(id='p2:assemble', kind='assemble', lane=Lane.CPU, priority=(1, 2, 9, 0), deps=['p2:shot1:qa']), fn=lambda _t: 'p2_done')

                ok = sched.wait(lambda s: s.get('p1:shot1:qa').status == 'blocked_hitl' and s.get('p2:assemble').status == 'done', timeout=5)
                self.assertTrue(ok)
                # p1 assemble stays pending until human approves
                self.assertEqual(sched.get('p1:assemble').status, 'pending')

                # Human approves p1:shot1:qa -> p1:assemble unblocks and finishes
                self.assertTrue(sched.resolve_hitl('p1:shot1:qa'))
                self.assertTrue(sched.wait(lambda s: s.get('p1:assemble').status == 'done', timeout=5))
            finally:
                sched.shutdown()

    def test_gpu_model_family_batching_with_anti_starvation(self):
        with tempfile.TemporaryDirectory() as tmp:
            connect = _make_connect(Path(tmp) / 'batch.db')
            sched = PipelineScheduler(connect, gpu_inflight=1, cpu_workers=1, api_workers=1, batch_max_skip=2)
            try:
                gate = threading.Event()
                order = []

                def _first(_t):
                    order.append('h3_0')
                    gate.wait(timeout=2)

                sched.submit(Task(id='h3_0', kind='r', lane=Lane.GPU, priority=(1, 0, 0, 0), model_family='h3'), fn=_first)
                # Wait until h3_0 starts running
                self.assertTrue(sched.wait(lambda s: s.get('h3_0').status == 'running', timeout=3))

                # Submit high-priority zimage + 3 h3 jobs while h3_0 holds the GPU lane
                sched.submit(Task(id='zi_1', kind='r', lane=Lane.GPU, priority=(1, 1, 0, 0), model_family='zimage'), fn=lambda _t: order.append('zi_1'))
                for k in range(1, 4):
                    sched.submit(Task(id=f'h3_{k}', kind='r', lane=Lane.GPU, priority=(1, 2, k, 0), model_family='h3'), fn=lambda _t, kk=k: order.append(f'h3_{kk}'))
                gate.set()

                self.assertTrue(sched.wait(lambda s: all(s.get(tid).status == 'done' for tid in ('h3_0', 'zi_1', 'h3_1', 'h3_2', 'h3_3')), timeout=5))
                # Because batch_max_skip=2, h3_1 and h3_2 batch ahead of zi_1, then zi_1 MUST run before h3_3 (anti-starvation)
                self.assertEqual(order, ['h3_0', 'h3_1', 'h3_2', 'zi_1', 'h3_3'])
            finally:
                sched.shutdown()


if __name__ == '__main__':
    unittest.main()
