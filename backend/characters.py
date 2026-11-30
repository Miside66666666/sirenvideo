"""Per-novel character bible and reference portrait storage."""
import re
import shutil
from contextlib import closing
from datetime import datetime, timezone
from pathlib import Path
from uuid import uuid4

IMAGE_FORMATS = {'.png', '.jpg', '.jpeg', '.webp'}
MAX_IMAGE_BYTES = 10 * 1024 * 1024
CHAR_ID_PATTERN = r'[a-z0-9_]{1,32}'

SAMPLE_ROLES = (
    ('lin_feng', '林枫', '年轻东亚男性，黑发、金丝眼镜、深色现代西装。', 'lin_feng_ref.png'),
    ('taylor', '泰勒', '六十岁美国官员，银灰短发、深灰西装，神情疲惫凝重。', 'taylor_ref.png'),
    ('neumann', '冯·诺依曼', '苍白瘦削的男性，穿旧西装并戴深色礼帽。', 'neumann_ref.png'),
    ('major_general', '少将', '五十岁左右军方将领，黑色短发、深橄榄绿军官常服、金色将星领章与肩章，面容威严。', 'major_general_ref.png'),
)

# Default per-character reference voice presets for MiniMax H3 ref_audios timbre locking.
# Lin Feng shares `yunxi` with his first-person Inner OS so spoken dialogue and inner monologue match seamlessly.
DEFAULT_ROLE_VOICE_PRESETS = {
    'lin_feng': (
        'yunxi', '+0%', '+0Hz',
        '看来地球联合理事会那边也很麻烦啊，不过没关系，一切都在我的掌控之中。',
    ),
    'taylor': (
        'yunyang', '-4%', '-6Hz',
        '从今天开始，所有人必须严格服从指挥，一切行动都在计划之中。',
    ),
    'neumann': (
        'yunjian', '-8%', '-8Hz',
        '您的计划早已被彻底看穿，然而这并不重要，因为主不在乎。',
    ),
    'major_general': (
        'yunjian', '+4%', '-4Hz',
        '在座各位的时间都很宝贵，我们聚集在这里是为了拯救整个人类文明！',
    ),
}


class CharacterError(Exception):
    pass


def _valid_image_header(suffix, header):
    if suffix == '.png':
        return header.startswith(b'\x89PNG\r\n\x1a\n')
    if suffix in ('.jpg', '.jpeg'):
        return header.startswith(b'\xff\xd8\xff')
    if suffix == '.webp':
        return len(header) >= 12 and header[:4] == b'RIFF' and header[8:12] == b'WEBP'
    return False


class CharacterLibrary:
    def __init__(self, connect, novel_directory, sample_dir=None):
        self.connect = connect
        self.novel_directory = novel_directory
        with closing(connect()) as db, db:
            db.execute("""
                CREATE TABLE IF NOT EXISTS characters (
                    id TEXT NOT NULL,
                    novel_id TEXT NOT NULL REFERENCES novels(id),
                    name TEXT NOT NULL,
                    appearance TEXT NOT NULL,
                    image_name TEXT,
                    created TEXT NOT NULL,
                    PRIMARY KEY (novel_id, id)
                )
            """)
            if sample_dir and sample_dir.is_dir():
                now = datetime.now(timezone.utc).isoformat()
                folder = self.directory('santi')
                folder.mkdir(parents=True, exist_ok=True)
                santi_exists = db.execute("SELECT 1 FROM novels WHERE id = 'santi'").fetchone()
                if santi_exists:
                    for char_id, name, appearance, filename in SAMPLE_ROLES:
                        source = sample_dir / filename
                        image_name = None
                        if source.is_file():
                            image_name = f'{char_id}.png'
                            target = folder / image_name
                            if not target.is_file():
                                shutil.copyfile(source, target)
                        db.execute(
                            'INSERT OR IGNORE INTO characters VALUES (?, ?, ?, ?, ?, ?)',
                            (char_id, 'santi', name, appearance, image_name, now),
                        )

    def directory(self, novel_id):
        return self.novel_directory(novel_id) / 'characters'

    @staticmethod
    def image_url(novel_id, char_id, image_name):
        return f'/api/novels/{novel_id}/characters/{char_id}/image?v={image_name}' if image_name else None

    def _serialize(self, row):
        voice_path = self.voice_ref_path(row['novel_id'], row['id'])
        return {
            'id': row['id'],
            'name': row['name'],
            'appearance': row['appearance'],
            'imageUrl': self.image_url(row['novel_id'], row['id'], row['image_name']),
            'hasVoiceRef': bool(voice_path),
            'voiceRefUrl': f'/api/novels/{row["novel_id"]}/voices/{row["id"]}' if voice_path else None,
        }

    def list_for(self, novel_id):
        with closing(self.connect()) as db:
            rows = db.execute(
                'SELECT * FROM characters WHERE novel_id = ? ORDER BY created, id',
                (novel_id,),
            ).fetchall()
        return [self._serialize(row) for row in rows]

    def get(self, novel_id, char_id):
        with closing(self.connect()) as db:
            row = db.execute(
                'SELECT * FROM characters WHERE novel_id = ? AND id = ?',
                (novel_id, char_id),
            ).fetchone()
        return self._serialize(row) if row else None

    def prompt_entries(self, novel_id):
        with closing(self.connect()) as db:
            rows = db.execute(
                'SELECT id, name, appearance, image_name FROM characters WHERE novel_id = ? ORDER BY created, id',
                (novel_id,),
            ).fetchall()
        return [
            {'id': row['id'], 'name': row['name'], 'appearance': row['appearance'], 'hasImage': bool(row['image_name'])}
            for row in rows
        ]

    def _validate_fields(self, name, appearance):
        if not isinstance(name, str) or not 1 <= len(name.strip()) <= 40 or any(ord(c) < 32 for c in name):
            raise CharacterError('角色名称需要 1 到 40 个字符。')
        if not isinstance(appearance, str) or not 1 <= len(appearance.strip()) <= 400:
            raise CharacterError('角色外貌与服装描述需要 1 到 400 个字符。')
        return name.strip(), appearance.strip()

    def create(self, novel_id, name, appearance):
        clean_name, clean_appearance = self._validate_fields(name, appearance)
        char_id = 'c_' + uuid4().hex[:10]
        now = datetime.now(timezone.utc).isoformat()
        with closing(self.connect()) as db, db:
            duplicate = db.execute(
                'SELECT 1 FROM characters WHERE novel_id = ? AND name = ?',
                (novel_id, clean_name),
            ).fetchone()
            if duplicate:
                raise CharacterError(f'已存在名为「{clean_name}」的角色。')
            db.execute(
                'INSERT INTO characters VALUES (?, ?, ?, ?, ?, ?)',
                (char_id, novel_id, clean_name, clean_appearance, None, now),
            )
        return self.get(novel_id, char_id)

    def ensure(self, novel_id, char_id, name, appearance):
        """Idempotently register an auto-discovered character (by id or name) for v5 automation."""
        clean_id = re.sub(r'[^a-z0-9_]+', '_', (char_id or '').strip().lower()).strip('_')[:32]
        clean_name = (name or '').strip()[:40]
        clean_appearance = (appearance or '').strip()[:400] or f'{clean_name}，写实电影风格角色'
        if not clean_name:
            return None
        if not clean_id:
            clean_id = 'c_' + uuid4().hex[:10]
        now = datetime.now(timezone.utc).isoformat()
        with closing(self.connect()) as db, db:
            by_id = db.execute(
                'SELECT id FROM characters WHERE novel_id = ? AND id = ?',
                (novel_id, clean_id),
            ).fetchone()
            if by_id:
                return self.get(novel_id, by_id['id'])
            by_name = db.execute(
                'SELECT id FROM characters WHERE novel_id = ? AND name = ?',
                (novel_id, clean_name),
            ).fetchone()
            if by_name:
                return self.get(novel_id, by_name['id'])
            db.execute(
                'INSERT INTO characters VALUES (?, ?, ?, ?, ?, ?)',
                (clean_id, novel_id, clean_name, clean_appearance, None, now),
            )
        return self.get(novel_id, clean_id)

    def attach_local_image(self, novel_id, char_id, image_name):
        """Bind a generated portrait PNG inside characters/ directory to an existing character row."""
        target = self.directory(novel_id) / image_name
        if not target.is_file():
            return None
        with closing(self.connect()) as db, db:
            row = db.execute(
                'SELECT id FROM characters WHERE novel_id = ? AND id = ?',
                (novel_id, char_id),
            ).fetchone()
            if not row:
                return None
            db.execute(
                'UPDATE characters SET image_name = ? WHERE novel_id = ? AND id = ?',
                (image_name, novel_id, char_id),
            )
        return self.get(novel_id, char_id)

    def update(self, novel_id, char_id, name, appearance):
        clean_name, clean_appearance = self._validate_fields(name, appearance)
        with closing(self.connect()) as db, db:
            existing = db.execute(
                'SELECT 1 FROM characters WHERE novel_id = ? AND id = ?',
                (novel_id, char_id),
            ).fetchone()
            if not existing:
                return None
            duplicate = db.execute(
                'SELECT 1 FROM characters WHERE novel_id = ? AND name = ? AND id != ?',
                (novel_id, clean_name, char_id),
            ).fetchone()
            if duplicate:
                raise CharacterError(f'已存在名为「{clean_name}」的角色。')
            db.execute(
                'UPDATE characters SET name = ?, appearance = ? WHERE novel_id = ? AND id = ?',
                (clean_name, clean_appearance, novel_id, char_id),
            )
        return self.get(novel_id, char_id)

    def delete(self, novel_id, char_id):
        with closing(self.connect()) as db, db:
            row = db.execute(
                'SELECT image_name FROM characters WHERE novel_id = ? AND id = ?',
                (novel_id, char_id),
            ).fetchone()
            if not row:
                return False
            db.execute('DELETE FROM characters WHERE novel_id = ? AND id = ?', (novel_id, char_id))
        if row['image_name']:
            (self.directory(novel_id) / row['image_name']).unlink(missing_ok=True)
        return True

    def save_image(self, novel_id, char_id, filename, size, stream):
        if not filename or any(char in filename for char in ('/', '\\', '\0', '\r', '\n')):
            raise CharacterError('图片文件名无效。')
        suffix = Path(filename).suffix.lower()
        if suffix not in IMAGE_FORMATS:
            raise CharacterError('只支持 PNG、JPG 或 WebP 参考图。')
        if not 0 < size <= MAX_IMAGE_BYTES:
            raise CharacterError('请上传 10 MB 以内的非空参考图。')
        with closing(self.connect()) as db:
            row = db.execute(
                'SELECT image_name FROM characters WHERE novel_id = ? AND id = ?',
                (novel_id, char_id),
            ).fetchone()
        if not row:
            return None
        folder = self.directory(novel_id)
        folder.mkdir(parents=True, exist_ok=True)
        stored_name = f'{char_id}_{uuid4().hex[:8]}{suffix}'
        target = folder / stored_name
        partial = folder / f'.{stored_name}.part'
        try:
            with partial.open('xb') as output:
                header = stream.read(min(size, 16))
                if not _valid_image_header(suffix, header):
                    raise CharacterError('无法识别该图片格式，请上传有效的 PNG、JPG 或 WebP。')
                output.write(header)
                remaining = size - len(header)
                while remaining:
                    chunk = stream.read(min(remaining, 256 * 1024))
                    if not chunk:
                        raise CharacterError('参考图未完整上传，请重试。')
                    output.write(chunk)
                    remaining -= len(chunk)
            partial.replace(target)
        except Exception:
            partial.unlink(missing_ok=True)
            raise
        with closing(self.connect()) as db, db:
            db.execute(
                'UPDATE characters SET image_name = ? WHERE novel_id = ? AND id = ?',
                (stored_name, novel_id, char_id),
            )
        if row['image_name'] and row['image_name'] != stored_name:
            (folder / row['image_name']).unlink(missing_ok=True)
        return self.get(novel_id, char_id)

    def image_path(self, novel_id, char_id):
        if not re.fullmatch(CHAR_ID_PATTERN, char_id or ''):
            return None
        with closing(self.connect()) as db:
            row = db.execute(
                'SELECT image_name FROM characters WHERE novel_id = ? AND id = ?',
                (novel_id, char_id),
            ).fetchone()
        if not row or not row['image_name']:
            return None
        path = self.directory(novel_id) / row['image_name']
        return path if path.is_file() else None

    def voice_ref_path(self, novel_id, char_id):
        """Return an existing dramatic voice reference WAV for H3 ref_audios locking (never flat Edge-TTS)."""
        if not re.fullmatch(CHAR_ID_PATTERN, char_id or ''):
            return None
        folder = self.directory(novel_id)
        for ext in ('.wav', '.mp3', '.flac'):
            custom = folder / f'{char_id}_voice{ext}'
            if custom.is_file() and custom.stat().st_size > 4000:
                return custom
        return None

    def cache_voice_ref_from_video(self, novel_id, char_id, source_video, max_seconds=3.5):
        """Extract a tight, zero-dead-air dramatic acting vocal master (2.0-3.5s pure speech) for H3 ref_audios."""
        if not re.fullmatch(CHAR_ID_PATTERN, char_id or '') or self.voice_ref_path(novel_id, char_id):
            return None
        import media
        folder = self.directory(novel_id)
        folder.mkdir(parents=True, exist_ok=True)
        target = folder / f'{char_id}_voice.wav'
        pending = folder / f'.{char_id}_voice_{uuid4().hex[:8]}.wav'
        try:
            media.ffmpeg(
                '-y', '-i', str(source_video), '-vn',
                '-af', 'highpass=f=120,lowpass=f=7600,'
                       'silenceremove=start_periods=1:start_duration=0.10:start_threshold=-28dB:'
                       'stop_periods=-1:stop_duration=0.35:stop_threshold=-30dB,'
                       'areverse,silenceremove=start_periods=1:start_duration=0.06:start_threshold=-30dB,areverse,'
                       'loudnorm=I=-16:TP=-1.5:LRA=9',
                '-t', f'{float(max_seconds):.2f}', '-ar', '44100', '-ac', '1', '-c:a', 'pcm_s16le', str(pending),
            )
            dur = float(media.probe(pending, 'format=duration').get('format', {}).get('duration', 0) or 0)
            if dur >= 1.2 and pending.stat().st_size > 16000:
                pending.replace(target)
                return target
        except Exception:
            pass
        finally:
            pending.unlink(missing_ok=True)
        return None
