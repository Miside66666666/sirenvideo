"""Adaptive single/multi-GPU ComfyUI node pool and dynamic cluster discovery."""
import json
import socket
import time
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from pathlib import Path
from threading import RLock
from urllib.parse import urlsplit

import media

DEFAULT_PROBE_PORTS = range(18188, 18196)


class ComfyPool:
    """Manage 1..N ComfyUI endpoints dynamically with least-loaded node selection."""

    def __init__(self, spec, nodes_file=None):
        self.raw_spec = (spec or '').strip()
        self.nodes_file = Path(nodes_file) if nodes_file else None
        self.lock = RLock()
        self.inflight = {}
        self._health_cache = {}

    @property
    def enabled(self):
        return bool(self.raw_spec)

    def _file_urls(self):
        if not self.nodes_file or not self.nodes_file.is_file():
            return []
        try:
            payload = json.loads(self.nodes_file.read_text(encoding='utf-8'))
            urls = payload.get('urls') if isinstance(payload, dict) else []
            return [u.rstrip('/') for u in urls if isinstance(u, str) and u.strip()]
        except (OSError, ValueError):
            return []

    def configured_urls(self):
        if not self.raw_spec:
            return []
        if self.raw_spec.lower() == 'auto':
            urls = self._file_urls()
            if urls:
                return urls
            return [f'http://127.0.0.1:{port}' for port in DEFAULT_PROBE_PORTS]
        seen, result = set(), []
        for part in self.raw_spec.split(','):
            clean = part.strip().rstrip('/')
            if clean and clean not in seen:
                seen.add(clean)
                result.append(clean)
        if len(result) == 1:
            # Automatically append sibling GPU nodes registered by cloud_multi_gpu.py when available.
            for extra in self._file_urls():
                if extra not in seen:
                    seen.add(extra)
                    result.append(extra)
        return result

    @staticmethod
    def probe_node(url, timeout=1.5):
        info = {
            'url': url, 'healthy': False, 'gpuName': None,
            'vramFreeGB': None, 'vramTotalGB': None,
            'running': 0, 'pending': 0, 'error': None,
        }
        try:
            parsed = urlsplit(url)
            port = parsed.port or (443 if parsed.scheme == 'https' else 80)
            with socket.create_connection((parsed.hostname or '127.0.0.1', port), timeout=0.35):
                pass
            stats = media.request_json(f'{url}/system_stats', timeout=timeout)
            if not isinstance(stats, dict) or 'system' not in stats:
                info['error'] = 'missing system_stats'
                return info
            devices = stats.get('devices') or []
            if devices:
                dev = devices[0]
                info['gpuName'] = dev.get('name')
                v_free = dev.get('vram_free') or 0
                v_total = dev.get('vram_total') or 0
                info['vramFreeGB'] = round(v_free / (1024 ** 3), 2) if v_free else None
                info['vramTotalGB'] = round(v_total / (1024 ** 3), 2) if v_total else None
            queue = media.request_json(f'{url}/queue', timeout=timeout)
            info['running'] = len(queue.get('queue_running', []))
            info['pending'] = len(queue.get('queue_pending', []))
            info['healthy'] = True
        except Exception as error:
            info['error'] = str(error)[:160]
        return info

    def _probe_many(self, urls):
        if len(urls) <= 1:
            return {u: self.probe_node(u) for u in urls}
        with ThreadPoolExecutor(max_workers=len(urls)) as ex:
            return dict(zip(urls, ex.map(self.probe_node, urls)))

    def status(self, force_refresh=False):
        urls = self.configured_urls()
        now = time.monotonic()
        results, to_probe = {}, []
        with self.lock:
            for url in urls:
                cached = self._health_cache.get(url)
                if not force_refresh and cached and now - cached[0] < 3.0:
                    results[url] = dict(cached[1])
                else:
                    to_probe.append(url)
        if to_probe:
            fresh = self._probe_many(to_probe)
            with self.lock:
                stamp = time.monotonic()
                for url, info in fresh.items():
                    self._health_cache[url] = (stamp, info)
                    results[url] = dict(info)
        ordered = []
        with self.lock:
            for url in urls:
                node = results[url]
                node['inflight'] = self.inflight.get(url, 0)
                ordered.append(node)
        healthy = [item for item in ordered if item['healthy']]
        if self.raw_spec.lower() == 'auto' and healthy:
            # In auto-scan mode, omit unstarted trailing ports from cluster summary.
            file_set = set(self._file_urls())
            ordered = [item for item in ordered if item['healthy'] or item['url'] in file_set]
        mode = 'multi-gpu' if len(healthy) >= 2 else ('single-gpu' if len(healthy) == 1 else 'offline')
        return {
            'configured': len(urls),
            'healthyCount': len(healthy),
            'mode': mode,
            'nodes': ordered,
        }

    def healthy_urls(self):
        snap = self.status(force_refresh=True)
        healthy = [item['url'] for item in snap['nodes'] if item['healthy']]
        if healthy:
            return healthy
        configured = self.configured_urls()
        return configured[:1] if self.raw_spec.lower() != 'auto' else []

    def primary_url(self):
        urls = self.healthy_urls() or self.configured_urls()
        return urls[0] if urls else None

    def max_workers(self):
        snap = self.status(force_refresh=True)
        return max(1, snap['healthyCount'])

    @contextmanager
    def acquire(self):
        """Lease the least-busy healthy ComfyUI node and track local inflight concurrency."""
        urls = self.configured_urls()
        probes = self._probe_many(urls)
        with self.lock:
            now = time.monotonic()
            for url, info in probes.items():
                self._health_cache[url] = (now, info)
            healthy = [info for info in probes.values() if info['healthy']]
            if healthy:
                chosen = min(
                    healthy,
                    key=lambda item: (
                        self.inflight.get(item['url'], 0) + item['running'] + item['pending'],
                        self.inflight.get(item['url'], 0),
                        item['url'],
                    ),
                )['url']
            elif urls and self.raw_spec.lower() != 'auto':
                chosen = urls[0]
            else:
                raise RuntimeError('当前没有在线的 ComfyUI GPU 节点，请先确认云端显卡与隧道已启动。')
            self.inflight[chosen] = self.inflight.get(chosen, 0) + 1
        try:
            yield chosen
        finally:
            with self.lock:
                self.inflight[chosen] = max(0, self.inflight.get(chosen, 0) - 1)
