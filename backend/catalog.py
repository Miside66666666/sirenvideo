"""Local novel catalog and file storage."""
import json
import re
import shutil
import sqlite3
from contextlib import closing
from datetime import datetime, timezone
from pathlib import Path
from uuid import uuid4

from chapters import ChapterLibrary
from characters import CharacterLibrary
from idempotency import GenerationLedger

DEMO_NOVEL = 'santi'
DEMO_CLIP = 'opening'
FORMATS = {'.txt', '.md', '.pdf'}
MAX_SOURCE_BYTES = 25 * 1024 * 1024
ID_PATTERN = r'(?:santi|[0-9a-f]{32})'


class CatalogError(Exception):
    pass


class Catalog:
    def __init__(self, root, sample, sample_source=None):
        self.root = root
        root.mkdir(parents=True, exist_ok=True)
        self.database = root / 'catalog.sqlite3'
        with closing(self.connect()) as db:
            db.execute('PRAGMA journal_mode = WAL')
        self.clip_dir = self.directory(DEMO_NOVEL) / 'clips' / DEMO_CLIP
        self.assets = self.clip_dir / 'assets'
        self.jobs = self.clip_dir / 'jobs'
        self.assets.mkdir(parents=True, exist_ok=True)
        self.jobs.mkdir(exist_ok=True)
        for source in sample.iterdir():
            if source.is_file():
                self.copy_missing(source, self.assets / source.name)
        self.migrate_versions()
        with closing(self.connect()) as db, db:
            db.executescript("""
                CREATE TABLE IF NOT EXISTS novels (
                    id TEXT PRIMARY KEY, title TEXT NOT NULL, original_name TEXT,
                    extension TEXT, file_size INTEGER, created TEXT NOT NULL
                );
                CREATE TABLE IF NOT EXISTS clips (
                    id TEXT NOT NULL, novel_id TEXT NOT NULL REFERENCES novels(id),
                    title TEXT NOT NULL, chapter INTEGER NOT NULL,
                    duration INTEGER NOT NULL, shot_count INTEGER NOT NULL,
                    PRIMARY KEY (novel_id, id)
                );
            """)
            db.execute('INSERT OR IGNORE INTO novels (id, title, created) VALUES (?, ?, ?)',
                       (DEMO_NOVEL, '破壁三体', self.now()))
            shot_count = len(json.loads((self.assets / 'plan.json').read_text(encoding='utf-8')))
            db.execute('INSERT OR IGNORE INTO clips VALUES (?, ?, ?, ?, ?, ?)',
                       (DEMO_CLIP, DEMO_NOVEL, '第一章开场', 1, shot_count * 5, shot_count))
            if sample_source and sample_source.is_file() and sample_source.suffix.lower() in FORMATS:
                extension = sample_source.suffix.lower()
                destination = self.source_path(DEMO_NOVEL, extension)
                destination.parent.mkdir(exist_ok=True)
                self.copy_missing(sample_source, destination)
                db.execute('UPDATE novels SET original_name = ?, extension = ?, file_size = ? WHERE id = ?',
                           (sample_source.name, extension, destination.stat().st_size, DEMO_NOVEL))

        self.characters = CharacterLibrary(self.connect, self.directory, self.assets)
        self.chapters = ChapterLibrary(self.connect, self.get_source, self.directory, self.characters)
        self.ledger = GenerationLedger(self.connect, root / 'render_cache')

    def directory(self, novel_id):
        return self.root / 'novels' / novel_id

    def source_path(self, novel_id, extension):
        return self.directory(novel_id) / 'source' / f'original{extension}'

    def connect(self):
        db = sqlite3.connect(self.database, timeout=30.0)
        db.row_factory = sqlite3.Row
        db.execute('PRAGMA busy_timeout = 15000')
        db.execute('PRAGMA foreign_keys = ON')
        return db

    @staticmethod
    def now():
        return datetime.now(timezone.utc).isoformat()

    @staticmethod
    def copy_missing(source, destination):
        if destination.is_file():
            return
        partial = destination.with_name(f'.{destination.name}.{uuid4().hex}.part')
        try:
            shutil.copyfile(source, partial)
            partial.replace(destination)
        finally:
            partial.unlink(missing_ok=True)

    def migrate_versions(self):
        state = self.root / 'state.json'
        target = self.jobs / 'state.json'
        if not state.is_file() or target.is_file():
            return
        snapshot = json.loads(state.read_text(encoding='utf-8'))
        for job in snapshot['jobs']:
            if not re.fullmatch('[0-9a-f]{32}', job):
                continue
            old = self.root / job
            if old.is_dir():
                for source in old.iterdir():
                    if source.is_file() and not source.name.endswith(('.part', '.part.mp4', '.part.png')):
                        destination = self.jobs / job / source.name
                        destination.parent.mkdir(exist_ok=True)
                        self.copy_missing(source, destination)
        self.copy_missing(state, target)

    def add_novel(self, filename, title, size, stream):
        if not filename or len(filename) > 255 or any(char in filename for char in ('/', '\\', '\0', '\r', '\n')):
            raise CatalogError('原稿文件名无效。')
        suffix = Path(filename).suffix.lower()
        if suffix not in FORMATS:
            raise CatalogError('只支持 TXT、Markdown 和 PDF 原稿。')
        if not 0 < size <= MAX_SOURCE_BYTES:
            raise CatalogError('请上传 25 MB 以内的非空文件。')
        title = title.strip() or Path(filename).stem.strip()
        if not 1 <= len(title) <= 100 or any(ord(char) < 32 for char in title):
            raise CatalogError('小说名称需要 1 到 100 个字符。')
        novel_id = uuid4().hex
        path = self.source_path(novel_id, suffix)
        path.parent.mkdir(parents=True, exist_ok=False)
        partial = path.with_suffix('.part')
        try:
            with partial.open('xb') as output:
                remaining = size
                first = True
                while remaining:
                    chunk = stream.read(min(remaining, 256 * 1024))
                    if not chunk:
                        raise CatalogError('文件没有完整上传，请重试。')
                    if first and suffix == '.pdf' and b'%PDF-' not in chunk[:1024]:
                        raise CatalogError('该文件无法识别为 PDF。')
                    first = False
                    output.write(chunk)
                    remaining -= len(chunk)
            partial.replace(path)
            with closing(self.connect()) as db, db:
                db.execute('INSERT INTO novels VALUES (?, ?, ?, ?, ?, ?)',
                           (novel_id, title, filename, suffix, size, self.now()))
        except Exception:
            partial.unlink(missing_ok=True)
            path.unlink(missing_ok=True)
            path.parent.rmdir()
            path.parent.parent.rmdir()
            raise
        return self.novel(novel_id)

    @staticmethod
    def clip_json(row):
        return {
            'id': row['id'], 'title': row['title'], 'chapter': row['chapter'],
            'duration': row['duration'], 'shotCount': row['shot_count'],
            'cover': '/media/sample/shot_006.jpg' if row['novel_id'] == DEMO_NOVEL else None,
        }

    def _passage_clips(self, novel_id):
        """Discover real generated passage clips (p{chapter}-{passage}) with shot MP4s, newest chapter first."""
        pv_root = self.chapters.novel_directory(novel_id) / 'passage_videos'
        if not pv_root.is_dir():
            return []
        found = []
        for chap_dir in pv_root.iterdir():
            if not chap_dir.is_dir() or not chap_dir.name.isdigit():
                continue
            chap_num = int(chap_dir.name)
            gen_root = chap_dir / '.generation'
            if not gen_root.is_dir():
                continue
            for p_dir in gen_root.iterdir():
                if not p_dir.is_dir() or not p_dir.name.isdigit():
                    continue
                shots = sorted(p_dir.glob('shot-[0-9][0-9].mp4'))
                if not shots:
                    continue
                p_num = int(p_dir.name)
                found.append((
                    -chap_num, p_num,
                    {
                        'id': f'p{chap_num}-{p_num}',
                        'title': f'第{chap_num}章 · 片段 {p_num}',
                        'chapter': chap_num,
                        'passage': p_num,
                        'duration': len(shots) * 5,
                        'shotCount': len(shots),
                        'cover': f'/media/passages/{novel_id}/{chap_num}/{p_num}/shot-01-poster.jpg',
                    },
                ))
        found.sort(key=lambda item: (item[0], item[1]))
        return [item[2] for item in found]

    def _novel_clips(self, novel_id, db_clips):
        real_clips = self._passage_clips(novel_id)
        if real_clips:
            return real_clips
        return [self.clip_json(clip) for clip in db_clips if clip['novel_id'] == novel_id]

    def _novel_cover(self, novel_id):
        scenes = self.chapters.list_scenes(novel_id)
        if scenes:
            return scenes[0]['imageUrl']
        return '/media/sample/shot_001.jpg' if novel_id == DEMO_NOVEL else None

    def novel_json(self, row, clips, chapter_count=0, character_count=0):
        novel_id = row['id']
        return {
            'id': novel_id, 'title': row['title'], 'created': row['created'],
            'cover': self._novel_cover(novel_id),
            'clips': clips,
            'chapterCount': chapter_count,
            'characterCount': character_count,
            'source': {'name': row['original_name'], 'size': row['file_size'],
                       'url': f'/api/novels/{novel_id}/source'} if row['extension'] else None,
        }

    def list_novels(self):
        with closing(self.connect()) as db:
            novels = db.execute('SELECT * FROM novels ORDER BY created DESC, id').fetchall()
            clips = db.execute('SELECT * FROM clips ORDER BY chapter, title').fetchall()
            chapter_counts = dict(db.execute('SELECT novel_id, COUNT(*) FROM chapters GROUP BY novel_id').fetchall())
            character_counts = dict(db.execute('SELECT novel_id, COUNT(*) FROM characters GROUP BY novel_id').fetchall())
        return [
            self.novel_json(
                novel,
                self._novel_clips(novel['id'], clips),
                chapter_counts.get(novel['id'], 0),
                character_counts.get(novel['id'], 0),
            )
            for novel in novels
        ]

    def novel(self, novel_id):
        with closing(self.connect()) as db:
            row = db.execute('SELECT * FROM novels WHERE id = ?', (novel_id,)).fetchone()
            if row is None:
                return None
            clips = db.execute('SELECT * FROM clips WHERE novel_id = ? ORDER BY chapter, title',
                               (novel_id,)).fetchall()
            chapter_count = db.execute('SELECT COUNT(*) FROM chapters WHERE novel_id = ?', (novel_id,)).fetchone()[0]
            character_count = db.execute('SELECT COUNT(*) FROM characters WHERE novel_id = ?', (novel_id,)).fetchone()[0]
        return self.novel_json(row, self._novel_clips(novel_id, clips), chapter_count, character_count)

    def get_source(self, novel_id):
        with closing(self.connect()) as db:
            row = db.execute('SELECT original_name, extension FROM novels WHERE id = ?', (novel_id,)).fetchone()
        if row and row['extension']:
            return self.source_path(novel_id, row['extension']), row['original_name']