"""Stage 3: Live GPU / CPU / Pipeline-Lane Utilization Monitor (ring buffer + JSONL log)."""
import collections
import json
import os
import subprocess
import threading
import time
from pathlib import Path

try:
    import psutil
except ImportError:
    psutil = None


def _sample_nvidia_smi():
    try:
        out = subprocess.check_output(
            [
                'nvidia-smi',
                '--query-gpu=utilization.gpu,memory.used,memory.total',
                '--format=csv,noheader,nounits',
            ],
            stderr=subprocess.DEVNULL,
            text=True,
            timeout=2.5,
        ).strip()
        if not out:
            return None, None, None
        first = out.splitlines()[0]
        parts = [p.strip() for p in first.split(',')]
        if len(parts) >= 3:
            return float(parts[0]), float(parts[1]), float(parts[2])
    except Exception:
        pass
    return None, None, None


def _sample_cpu_ram():
    if psutil is not None:
        try:
            cpu = float(psutil.cpu_percent(interval=None))
            ram = float(psutil.virtual_memory().percent)
            return round(cpu, 1), round(ram, 1)
        except Exception:
            pass
    try:
        load1 = os.getloadavg()[0]
        cores = max(1, os.cpu_count() or 1)
        return round(min(100.0, (load1 / cores) * 100.0), 1), None
    except Exception:
        return None, None


class ResourceMonitor:
    """Samples host GPU/CPU and scheduler lane depths every `interval_sec` seconds."""

    def __init__(self, log_dir: Path, scheduler=None, interval_sec: float = 2.0, max_samples: int = 3600):
        self.log_dir = Path(log_dir)
        self.scheduler = scheduler
        self.interval_sec = max(0.5, float(interval_sec))
        self._buf = collections.deque(maxlen=max(60, int(max_samples)))
        self._lock = threading.Lock()
        self._stop = threading.Event()
        self._thread = None
        self.log_path = self.log_dir / 'utilization.jsonl'
        if psutil is not None:
            try:
                psutil.cpu_percent(interval=None)
            except Exception:
                pass

    def sample_once(self):
        gpu_pct, vram_used, vram_total = _sample_nvidia_smi()
        cpu_pct, ram_pct = _sample_cpu_ram()
        snap = self.scheduler.snapshot() if self.scheduler is not None else {'lanes': {}}
        lanes_summary = {}
        for lane_name in ('gpu', 'cpu', 'api'):
            info = (snap.get('lanes') or {}).get(lane_name) or {}
            lanes_summary[lane_name] = {
                'ready': int(info.get('ready', 0)),
                'running': int(info.get('running', 0)),
                'pending': int(info.get('pending', 0)),
            }
        point = {
            'ts': round(time.time(), 2),
            'gpuPct': gpu_pct,
            'vramUsedMB': vram_used,
            'vramTotalMB': vram_total,
            'cpuPct': cpu_pct,
            'ramPct': ram_pct,
            'lanes': lanes_summary,
        }
        with self._lock:
            self._buf.append(point)
        try:
            self.log_dir.mkdir(parents=True, exist_ok=True)
            with self.log_path.open('a', encoding='utf-8') as fh:
                fh.write(json.dumps(point, ensure_ascii=False) + '\n')
        except Exception:
            pass
        return point

    def _loop(self):
        while not self._stop.is_set():
            try:
                self.sample_once()
            except Exception:
                pass
            self._stop.wait(self.interval_sec)

    def start(self):
        if self._thread is not None and self._thread.is_alive():
            return
        self._stop.clear()
        self._thread = threading.Thread(target=self._loop, name='resource-monitor', daemon=True)
        self._thread.start()

    def stop(self):
        self._stop.set()
        if self._thread is not None:
            self._thread.join(timeout=2.0)

    def query(self, since=None):
        with self._lock:
            items = list(self._buf)
        if since is not None:
            try:
                since_f = float(since)
                items = [p for p in items if p['ts'] >= since_f]
            except (TypeError, ValueError):
                pass
        gpus = [p['gpuPct'] for p in items if p.get('gpuPct') is not None]
        cpus = [p['cpuPct'] for p in items if p.get('cpuPct') is not None]
        summary = {
            'sampleCount': len(items),
            'avgGpuPct': round(sum(gpus) / len(gpus), 1) if gpus else None,
            'peakGpuPct': round(max(gpus), 1) if gpus else None,
            'avgCpuPct': round(sum(cpus) / len(cpus), 1) if cpus else None,
            'peakCpuPct': round(max(cpus), 1) if cpus else None,
            'latest': items[-1] if items else None,
        }
        return {
            'samples': items[-300:],
            'summary': summary,
            'scheduler': self.scheduler.snapshot() if self.scheduler is not None else None,
        }
