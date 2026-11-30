"""S3-compatible MinIO Object Storage layer with transparent local fallback and asset sync."""
import mimetypes
import os
import socket
import threading
import time
from pathlib import Path
from urllib.parse import urlsplit

try:
    import boto3
    from botocore.config import Config
    from botocore.exceptions import BotoCoreError, ClientError
except ImportError:  # pragma: no cover
    boto3 = None
    Config = None
    BotoCoreError = ClientError = Exception

DEFAULT_ENDPOINT = 'http://127.0.0.1:19000'
DEFAULT_CONSOLE = 'http://127.0.0.1:19001'
DEFAULT_ACCESS = 'minioadmin'
DEFAULT_SECRET = 'minioadmin123'
DEFAULT_BUCKET = 'story-rework-assets'


class ObjectStore:
    """Write-through S3/MinIO object store for videos, scene plates, character portraits, and voice WAVs."""

    def __init__(
        self,
        endpoint=None,
        access_key=None,
        secret_key=None,
        bucket=None,
        console_url=None,
        presign_redirect=None,
    ):
        self.endpoint = (endpoint if endpoint is not None else os.environ.get('MINIO_ENDPOINT', DEFAULT_ENDPOINT)).strip().rstrip('/')
        self.console_url = (console_url if console_url is not None else os.environ.get('MINIO_CONSOLE_URL', DEFAULT_CONSOLE)).strip().rstrip('/')
        self.access_key = access_key if access_key is not None else os.environ.get('MINIO_ACCESS_KEY', DEFAULT_ACCESS)
        self.secret_key = secret_key if secret_key is not None else os.environ.get('MINIO_SECRET_KEY', DEFAULT_SECRET)
        self.bucket = bucket if bucket is not None else os.environ.get('MINIO_BUCKET', DEFAULT_BUCKET)
        self.presign_redirect = (
            bool(presign_redirect)
            if presign_redirect is not None
            else os.environ.get('MINIO_PRESIGN_REDIRECT', '0') == '1'
        )
        self._lock = threading.Lock()
        self._client = None
        self._bucket_ready = False
        self._last_probe = (0.0, False)

    @property
    def configured(self):
        return bool(self.endpoint and boto3 is not None)

    def _tcp_open(self, timeout=0.35):
        if not self.endpoint:
            return False
        parsed = urlsplit(self.endpoint)
        host = parsed.hostname or '127.0.0.1'
        port = parsed.port or (443 if parsed.scheme == 'https' else 80)
        try:
            with socket.create_connection((host, port), timeout=timeout):
                return True
        except OSError:
            return False

    def is_available(self, force=False):
        if not self.configured:
            return False
        now = time.monotonic()
        if not force and now - self._last_probe[0] < 4.0:
            return self._last_probe[1]
        ok = self._tcp_open()
        self._last_probe = (now, ok)
        return ok

    def client(self):
        if not self.configured:
            return None
        with self._lock:
            if self._client is None:
                self._client = boto3.client(
                    's3',
                    endpoint_url=self.endpoint,
                    aws_access_key_id=self.access_key,
                    aws_secret_access_key=self.secret_key,
                    region_name='us-east-1',
                    config=Config(
                        signature_version='s3v4',
                        s3={'addressing_style': 'path'},
                        connect_timeout=2,
                        read_timeout=15,
                        retries={'max_attempts': 2},
                    ),
                )
            return self._client

    def ensure_bucket(self):
        if not self.is_available():
            return False
        if self._bucket_ready:
            return True
        cli = self.client()
        if cli is None:
            return False
        with self._lock:
            if self._bucket_ready:
                return True
            try:
                cli.head_bucket(Bucket=self.bucket)
            except ClientError:
                try:
                    cli.create_bucket(Bucket=self.bucket)
                except (ClientError, BotoCoreError):
                    return False
            except BotoCoreError:
                return False
            self._bucket_ready = True
            return True

    @staticmethod
    def key_for_scene(novel_id, filename):
        return f'novels/{novel_id}/scenes/{filename}'

    @staticmethod
    def key_for_character(novel_id, filename):
        return f'novels/{novel_id}/characters/{filename}'

    @staticmethod
    def key_for_voice(novel_id, char_id):
        return f'novels/{novel_id}/voices/{char_id}_voice.wav'

    @staticmethod
    def key_for_passage_video(novel_id, chapter, passage):
        return f'novels/{novel_id}/chapters/{int(chapter)}/passages/{int(passage)}.mp4'

    @staticmethod
    def key_for_chapter_video(novel_id, chapter):
        return f'novels/{novel_id}/chapters/{int(chapter)}/chapter.mp4'

    def put_file(self, key, local_path, content_type=None, skip_if_same_size=True):
        """Upload a local file to MinIO idempotently; returns True if uploaded/present."""
        local_path = Path(local_path)
        if not local_path.is_file() or not self.ensure_bucket():
            return False
        cli = self.client()
        size = local_path.stat().st_size
        if skip_if_same_size:
            try:
                head = cli.head_object(Bucket=self.bucket, Key=key)
                if int(head.get('ContentLength', -1)) == size:
                    return True
            except (ClientError, BotoCoreError):
                pass
        ctype = content_type or mimetypes.guess_type(local_path.name)[0] or 'application/octet-stream'
        try:
            cli.upload_file(str(local_path), self.bucket, key, ExtraArgs={'ContentType': ctype})
            return True
        except (ClientError, BotoCoreError, OSError):
            return False

    def put_file_async(self, key, local_path, content_type=None):
        """Mirror a newly created file to MinIO in a background thread so API/render latency stays zero."""
        if not self.is_available():
            return
        threading.Thread(
            target=self.put_file,
            args=(key, local_path, content_type, True),
            daemon=True,
        ).start()

    def presign_url(self, key, expires=3600):
        """Generate an S3 v4 pre-signed GET URL for direct streaming / Range playback from MinIO."""
        if not self.ensure_bucket():
            return None
        cli = self.client()
        try:
            cli.head_object(Bucket=self.bucket, Key=key)
            return cli.generate_presigned_url(
                'get_object',
                Params={'Bucket': self.bucket, 'Key': key},
                ExpiresIn=int(expires),
            )
        except (ClientError, BotoCoreError):
            return None

    def sync_local_data(self, data_dir):
        """Idempotently sync all local novel videos, scenes, portraits, and voice WAVs into MinIO."""
        data_dir = Path(data_dir)
        novels_dir = data_dir / 'novels'
        if not novels_dir.is_dir() or not self.ensure_bucket():
            return {'ok': False, 'uploaded': 0, 'skipped': 0, 'totalBytes': 0, 'error': 'MinIO 未连接或数据目录不存在'}
        uploaded, skipped, total_bytes = 0, 0, 0
        cli = self.client()

        def sync_one(key, path):
            nonlocal uploaded, skipped, total_bytes
            if not path.is_file():
                return
            sz = path.stat().st_size
            total_bytes += sz
            try:
                head = cli.head_object(Bucket=self.bucket, Key=key)
                if int(head.get('ContentLength', -1)) == sz:
                    skipped += 1
                    return
            except (ClientError, BotoCoreError):
                pass
            if self.put_file(key, path, skip_if_same_size=False):
                uploaded += 1

        for n_dir in sorted(novels_dir.iterdir()):
            if not n_dir.is_dir():
                continue
            nid = n_dir.name
            # 1. Fixed scene plates
            scenes_dir = n_dir / 'scenes'
            if scenes_dir.is_dir():
                for f in sorted(scenes_dir.iterdir()):
                    if f.is_file() and f.suffix.lower() in ('.png', '.jpg', '.jpeg', '.webp'):
                        sync_one(self.key_for_scene(nid, f.name), f)
            # 2. Character portraits & acting voice WAVs
            chars_dir = n_dir / 'characters'
            if chars_dir.is_dir():
                for f in sorted(chars_dir.iterdir()):
                    if not f.is_file():
                        continue
                    if f.name.endswith('_voice.wav'):
                        cid = f.name[:-len('_voice.wav')]
                        sync_one(self.key_for_voice(nid, cid), f)
                    elif f.suffix.lower() in ('.png', '.jpg', '.jpeg', '.webp'):
                        sync_one(self.key_for_character(nid, f.name), f)
            # 3. Passage & chapter videos
            pv_dir = n_dir / 'passage_videos'
            if pv_dir.is_dir():
                for chap_dir in sorted(pv_dir.iterdir()):
                    if not chap_dir.is_dir() or not chap_dir.name.isdigit():
                        continue
                    ch_num = int(chap_dir.name)
                    ch_mp4 = chap_dir / 'chapter.mp4'
                    if ch_mp4.is_file():
                        sync_one(self.key_for_chapter_video(nid, ch_num), ch_mp4)
                    for mp4 in sorted(chap_dir.glob('*.mp4')):
                        if mp4.stem.isdigit():
                            sync_one(self.key_for_passage_video(nid, ch_num, int(mp4.stem)), mp4)
        return {
            'ok': True,
            'bucket': self.bucket,
            'uploaded': uploaded,
            'skipped': skipped,
            'totalObjects': uploaded + skipped,
            'totalMB': round(total_bytes / (1024 ** 2), 2),
        }

    def stats(self, force=False):
        """Return live MinIO object storage metrics broken down by asset category."""
        online = self.is_available(force=force)
        base = {
            'backend': 'minio' if online else 'local',
            'online': online,
            'endpoint': self.endpoint,
            'consoleUrl': self.console_url,
            'bucket': self.bucket,
            'presignRedirect': self.presign_redirect,
            'totalObjects': 0,
            'totalBytes': 0,
            'totalMB': 0.0,
            'categories': {
                'videos': {'count': 0, 'bytes': 0, 'mb': 0.0},
                'scenes': {'count': 0, 'bytes': 0, 'mb': 0.0},
                'characters': {'count': 0, 'bytes': 0, 'mb': 0.0},
                'voices': {'count': 0, 'bytes': 0, 'mb': 0.0},
            },
            'recentObjects': [],
        }
        if not online or not self.ensure_bucket():
            return base
        cli = self.client()
        try:
            paginator = cli.get_paginator('list_objects_v2')
            items = []
            for page in paginator.paginate(Bucket=self.bucket):
                for obj in page.get('Contents') or []:
                    key = obj['Key']
                    sz = int(obj.get('Size') or 0)
                    base['totalObjects'] += 1
                    base['totalBytes'] += sz
                    if '/chapters/' in key:
                        cat = 'videos'
                    elif '/scenes/' in key:
                        cat = 'scenes'
                    elif '/voices/' in key:
                        cat = 'voices'
                    else:
                        cat = 'characters'
                    base['categories'][cat]['count'] += 1
                    base['categories'][cat]['bytes'] += sz
                    items.append({
                        'key': key,
                        'category': cat,
                        'sizeBytes': sz,
                        'lastModified': obj['LastModified'].isoformat() if obj.get('LastModified') else None,
                    })
            base['totalMB'] = round(base['totalBytes'] / (1024 ** 2), 2)
            for cat in base['categories'].values():
                cat['mb'] = round(cat['bytes'] / (1024 ** 2), 2)
            items.sort(key=lambda x: x.get('lastModified') or '', reverse=True)
            base['recentObjects'] = items[:15]
        except (ClientError, BotoCoreError):
            base['online'] = False
            base['backend'] = 'local'
        return base


_DEFAULT_STORE = None


def default_store():
    global _DEFAULT_STORE
    if _DEFAULT_STORE is None:
        _DEFAULT_STORE = ObjectStore()
    return _DEFAULT_STORE
