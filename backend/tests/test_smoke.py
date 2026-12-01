"""Zero-dependency standard-library smoke tests for Story-Rework server startup and HTTP routing."""
import json
import sys
import tempfile
import threading
import unittest
from concurrent.futures import ThreadPoolExecutor
from http.server import ThreadingHTTPServer
from pathlib import Path
from urllib.request import urlopen

BACKEND_DIR = Path(__file__).resolve().parent.parent
if str(BACKEND_DIR) not in sys.path:
    sys.path.insert(0, str(BACKEND_DIR))


class ServerSmokeTest(unittest.TestCase):
    def test_import_and_boot_demo_server(self):
        import server
        from catalog import Catalog
        from gpu_cluster import ComfyPool
        from lipsync_engine import LipSyncEngine
        from passage_video import ChapterAutomator, PassageJobs
        from pipeline_scheduler import PipelineScheduler
        from resource_monitor import ResourceMonitor
        from rework_studio import PassageClipStudio
        from speech_engine import SpeechEngine

        sample_dir = BACKEND_DIR / 'sample'
        self.assertTrue((sample_dir / 'plan.json').is_file(), 'Missing backend/sample/plan.json')

        with tempfile.TemporaryDirectory() as tmp:
            data_dir = Path(tmp)
            httpd = ThreadingHTTPServer(('127.0.0.1', 0), server.Handler)
            port = httpd.server_address[1]
            httpd.catalog = Catalog(data_dir, sample_dir, None)
            httpd.scheduler = PipelineScheduler(httpd.catalog.connect)
            httpd.comfy_pool = ComfyPool(None, data_dir / 'cluster_nodes.json')
            httpd.studio = server.Studio(httpd.catalog.assets, httpd.catalog.jobs, None)
            httpd.studio.worker = ThreadPoolExecutor(max_workers=2)
            httpd.passage_jobs = PassageJobs(
                httpd.catalog.chapters, httpd.studio.worker, httpd.catalog.assets, None,
                ledger=httpd.catalog.ledger, comfy_pool=httpd.comfy_pool, scheduler=httpd.scheduler,
            )
            httpd.chapter_automator = ChapterAutomator(httpd.catalog.chapters, httpd.passage_jobs)
            httpd.passage_studio = PassageClipStudio(
                httpd.catalog.chapters, httpd.catalog.assets, httpd.studio.worker, None,
                ledger=httpd.catalog.ledger, comfy_pool=httpd.comfy_pool,
            )
            httpd.speech_engine = SpeechEngine(data_dir / 'speech_cache')
            httpd.lipsync_engine = LipSyncEngine()
            httpd.monitor = ResourceMonitor(data_dir / 'logs', scheduler=httpd.scheduler)

            thread = threading.Thread(target=httpd.serve_forever, daemon=True)
            thread.start()
            try:
                with urlopen(f'http://127.0.0.1:{port}/api/novels', timeout=10) as resp:
                    self.assertEqual(resp.status, 200)
                    payload = json.loads(resp.read().decode('utf-8'))
                novels = payload.get('novels', [])
                self.assertTrue(any(n.get('id') == 'santi' for n in novels), f'Demo novel missing: {novels}')

                with urlopen(f'http://127.0.0.1:{port}/api/system/utilization', timeout=10) as resp:
                    self.assertEqual(resp.status, 200)
                    util = json.loads(resp.read().decode('utf-8'))
                self.assertIn('summary', util)
            finally:
                httpd.shutdown()
                httpd.server_close()
                httpd.scheduler.shutdown(wait=False)
                httpd.studio.worker.shutdown(wait=False)


if __name__ == '__main__':
    unittest.main()
