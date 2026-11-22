"""Content-addressed generation ledger and request idempotency for GPU calls."""
import hashlib
import json
import shutil
import sqlite3
from contextlib import closing
from datetime import datetime, timezone
from pathlib import Path
from threading import RLock


def file_sha256(path):
    """Return hex SHA-256 of an asset file, or empty string if absent."""
    if not path or not Path(path).is_file():
        return ''
    digest = hashlib.sha256()
    with Path(path).open('rb') as stream:
        for chunk in iter(lambda: stream.read(65536), b''):
            digest.update(chunk)
    return digest.hexdigest()


def build_fingerprint(wf_mode, prompt, seed, duration, quality='fast', frames=()):
    """Compute a deterministic SHA-256 fingerprint for an AI video generation call."""
    payload = {
        'mode': wf_mode or 'i2v',
        'prompt': (prompt or '').strip(),
        'seed': int(seed or 0),
        'duration': round(float(duration or 0), 3),
        'quality': quality or 'fast',
        'frames': [file_sha256(item) for item in frames if item],
    }
    raw = json.dumps(payload, ensure_ascii=False, sort_keys=True).encode('utf-8')
    return hashlib.sha256(raw).hexdigest()


class GenerationLedger:
    """Two-phase WAL ledger guaranteeing idempotent GPU consumption and artifact reuse."""

    def __init__(self, connect, cache_dir):
        self.connect = connect
        self.cache_dir = Path(cache_dir)
        self.cache_dir.mkdir(parents=True, exist_ok=True)
        self.lock = RLock()
        with closing(self.connect()) as db, db:
            db.executescript("""
                CREATE TABLE IF NOT EXISTS generation_ledger (
                    fingerprint TEXT PRIMARY KEY,
                    client_id TEXT UNIQUE NOT NULL,
                    idempotency_key TEXT UNIQUE,
                    prompt_id TEXT,
                    status TEXT NOT NULL,
                    artifact_path TEXT,
                    hits INTEGER NOT NULL DEFAULT 0,
                    created TEXT NOT NULL,
                    updated TEXT NOT NULL
                );
            """)

    @staticmethod
    def _now():
        return datetime.now(timezone.utc).isoformat()

    def lookup_request(self, idempotency_key):
        if not idempotency_key:
            return None
        with self.lock, closing(self.connect()) as db:
            row = db.execute(
                'SELECT * FROM generation_ledger WHERE idempotency_key = ?',
                (idempotency_key,),
            ).fetchone()
            return dict(row) if row else None

    def acquire(self, fingerprint, client_id, idempotency_key=None):
        """Acquire execution right or return reusable/active ledger record."""
        now = self._now()
        with self.lock, closing(self.connect()) as db, db:
            row = db.execute(
                'SELECT * FROM generation_ledger WHERE fingerprint = ?',
                (fingerprint,),
            ).fetchone()
            if row:
                record = dict(row)
                artifact = Path(record['artifact_path']) if record.get('artifact_path') else None
                if record['status'] == 'ready' and artifact and artifact.is_file():
                    db.execute(
                        'UPDATE generation_ledger SET hits = hits + 1, updated = ? WHERE fingerprint = ?',
                        (now, fingerprint),
                    )
                    record['hits'] += 1
                    return 'reuse', record
                if record['status'] in ('submitting', 'submitted'):
                    return 'active', record
                db.execute(
                    'UPDATE generation_ledger SET client_id = ?, idempotency_key = COALESCE(?, idempotency_key), '
                    'status = ?, prompt_id = NULL, updated = ? WHERE fingerprint = ?',
                    (client_id, idempotency_key, 'submitting', now, fingerprint),
                )
                return 'run', {'fingerprint': fingerprint, 'client_id': client_id, 'status': 'submitting'}
            try:
                db.execute(
                    'INSERT INTO generation_ledger '
                    '(fingerprint, client_id, idempotency_key, prompt_id, status, artifact_path, hits, created, updated) '
                    'VALUES (?, ?, ?, NULL, ?, NULL, 0, ?, ?)',
                    (fingerprint, client_id, idempotency_key, 'submitting', now, now),
                )
            except sqlite3.IntegrityError:
                # Concurrent identical idempotency_key or client_id fell through; inspect existing row cleanly.
                existing = db.execute(
                    'SELECT * FROM generation_ledger WHERE idempotency_key = ? OR client_id = ?',
                    (idempotency_key, client_id),
                ).fetchone()
                if existing:
                    return 'active', dict(existing)
                raise
            return 'run', {'fingerprint': fingerprint, 'client_id': client_id, 'status': 'submitting'}

    def mark_submitted(self, fingerprint, prompt_id):
        with self.lock, closing(self.connect()) as db, db:
            db.execute(
                'UPDATE generation_ledger SET status = ?, prompt_id = ?, updated = ? WHERE fingerprint = ?',
                ('submitted', prompt_id, self._now(), fingerprint),
            )

    def mark_ready(self, fingerprint, source_mp4):
        source = Path(source_mp4)
        cached = self.cache_dir / f'{fingerprint[:24]}.mp4'
        if source.is_file() and source.resolve() != cached.resolve():
            pending = cached.with_name(f'.{cached.stem}.part.mp4')
            shutil.copyfile(source, pending)
            pending.replace(cached)
        with self.lock, closing(self.connect()) as db, db:
            db.execute(
                'UPDATE generation_ledger SET status = ?, artifact_path = ?, updated = ? WHERE fingerprint = ?',
                ('ready', str(cached), self._now(), fingerprint),
            )
        return cached

    def mark_failed(self, fingerprint):
        with self.lock, closing(self.connect()) as db, db:
            db.execute(
                'UPDATE generation_ledger SET status = ?, updated = ? WHERE fingerprint = ?',
                ('failed', self._now(), fingerprint),
            )

    def stats(self):
        with self.lock, closing(self.connect()) as db:
            row = db.execute(
                'SELECT COUNT(*) AS totalEntries, '
                "SUM(CASE WHEN status = 'ready' THEN 1 ELSE 0 END) AS readyEntries, "
                'COALESCE(SUM(hits), 0) AS totalCacheHits '
                'FROM generation_ledger'
            ).fetchone()
            return {
                'totalEntries': int(row['totalEntries'] or 0),
                'readyEntries': int(row['readyEntries'] or 0),
                'totalCacheHits': int(row['totalCacheHits'] or 0),
            }
