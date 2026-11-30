"""Extract chapters and passage-based storyboard drafts from an uploaded manuscript."""
import json
import math
import re
import shutil
import time
import unicodedata
from contextlib import closing
from datetime import datetime, timezone
from subprocess import CalledProcessError
from threading import Lock
from uuid import uuid4

import media
import storage
from storyboard import StoryboardError, TRANSITIONS, VOICE_TYPES

MAX_EXTRACTED = 12_000_000
MAX_VIDEO_BYTES = 256 * 1024 * 1024
CHAPTER = re.compile(
    r'^(?P<label>第\s*[0-9零〇一二三四五六七八九十百千万萬两兩壹贰叁肆伍陆柒捌玖拾佰仟]+\s*[章节回節]'
    r'|(?:chapter)\s+[0-9ivxlcdm]+)(?P<title>(?:\s+.*|[：:、.\-—].*|'
    r'(?<=章).*)?)$', re.IGNORECASE,
)
SPECIAL = re.compile(r'^(序章|楔子|引子|前言|终章|終章|尾声|尾聲|后记|後記|番外)(?:[\s：:·\-—].*|[一二三四五六七八九十\d]+.*)?$')
TOC_TRAILER = re.compile(r'[.．·…]{2,}\s*\d+\s*$')
META = re.compile(r'^(?:书名|書名|作者|作品名|整理|制作|字数)\s*[:：]')
DIALOGUE = re.compile(r'“([^”\n]{1,100})”|「([^」\n]{1,100})」|"([^"\n]{1,100})"')


class ChapterError(Exception):
    """The manuscript or requested draft needs user action."""


def read_text(path):
    if path.suffix == '.pdf':
        try:
            from pypdf import PdfReader
        except ImportError as error:
            raise ChapterError('本机缺少 PDF 解析依赖。安装 pypdf 后再试。') from error
        try:
            reader = PdfReader(path)
            if reader.is_encrypted:
                raise ChapterError('PDF 受密码保护，请导入解密后的文件。')
            pages, length = [], 0
            for page in reader.pages:
                text = page.extract_text(extraction_mode='layout') or ''
                length += len(text)
                if length > MAX_EXTRACTED:
                    raise ChapterError('PDF 提取的正文太长，请拆成多份后导入。')
                pages.append(text)
            text = '\n\n'.join(pages)
        except ChapterError:
            raise
        except Exception as error:
            raise ChapterError('PDF 正文提取失败，请换成可读取的 PDF、TXT 或 Markdown。') from error
        if not any(char.isalnum() for char in text):
            raise ChapterError('没有提取到正文。扫描版 PDF 请先 OCR 成文本再导入。')
        return text
    raw = path.read_bytes()
    for encoding in ('utf-8-sig', 'utf-16' if raw.startswith((b'\xff\xfe', b'\xfe\xff')) else 'gb18030'):
        try:
            text = raw.decode(encoding)
            if '\x00' not in text:
                return text
        except UnicodeError:
            continue
    raise ChapterError('无法读取文本编码。请用 UTF-8、GB18030 或带 BOM 的 UTF-16 重存原稿。')


def identify_heading(line):
    text = line.strip()
    text = re.sub(r'^#{1,6}\s+|\s+#+$', '', text).strip()
    if text.startswith('**') and text.endswith('**'):
        text = text[2:-2].strip()
    if (text.startswith('【') and text.endswith('】')) or (text.startswith('[') and text.endswith(']')):
        text = text[1:-1].strip()
    normalized = unicodedata.normalize('NFKC', text)
    if len(normalized) > 105 or TOC_TRAILER.search(normalized):
        return None
    match = CHAPTER.fullmatch(normalized)
    if match:
        label = re.sub(r'\s+', ' ' if normalized.lower().startswith('chapter') else '', match['label'])
        if label.endswith('节') or label.lower().startswith('chapter') or label[-1] in '章回':
            original_label = re.match(r'第\s*[^章节回節]+[章节回節]|chapter\s+\S+', text, re.I)
            title = text[original_label.end():].lstrip(' \t：:、.－-—') if original_label else ''
            if title and (title.endswith(('。', '，', ',', '；', ';')) or '，' in title and '。' in title):
                return None
            return label, title or label
    if SPECIAL.fullmatch(normalized):
        return None, text
    return None


def clean_preamble(lines, seen):
    result = []
    for line in lines:
        value = line.strip()
        if not value or META.match(value) or value in ('目录', '目錄', '正文', 'Contents', 'Table of Contents'):
            continue
        heading = identify_heading(line)
        if heading in seen or TOC_TRAILER.search(value) or re.match(r'^\s*[-*]\s+\[.+\]\(#.+\)\s*$', line):
            continue
        result.append(line)
    return '\n'.join(result).strip()


def split_chapters(text):
    lines = text.replace('\r\n', '\n').replace('\r', '\n').replace('\f', '\n').split('\n')
    if not ''.join(lines).strip():
        raise ChapterError('原稿没有可拆分的正文。')
    headings = [(index, heading) for index, line in enumerate(lines)
                if (heading := identify_heading(line)) is not None]
    starts = []
    for position, (index, heading) in enumerate(headings):
        end = headings[position + 1][0] if position + 1 < len(headings) else len(lines)
        if any(line.strip() for line in lines[index + 1:end]):
            starts.append((index, heading))
    if not starts:
        return [(None, '全文', '\n'.join(lines).strip())]
    first = starts[0][0]
    preamble = clean_preamble(lines[:first], {heading for _, heading in starts})
    output = [(None, '卷首', preamble)] if preamble else []
    for position, (start, (label, title)) in enumerate(starts):
        end = starts[position + 1][0] if position + 1 < len(starts) else len(lines)
        output.append((label, title, '\n'.join(lines[start + 1:end]).strip()))
    return output


CONNECTORS = ('同样', '然而', '不过', '但是', '可是', '于是', '因此', '所以', '另一方面', '甚至', '而且', '一支', '这种')
SPEAKER_REACTION_CUES = (
    '循着声音', '顺着声音', '闻言', '听到', '听了', '挑了挑', '挑眉', '转头',
    '回头', '看向', '望向', '入目的', '冷笑', '反问', '回答', '答道', '说道', '问道',
)
SPEAKER_INTRO_CUES = ('冒出', '传来', '响起', '插话', '打断', '高喊', '质问', '问道', '问')


def _split_score(text, start, end, target):
    distance = abs(end - start - target)
    before = text[start:end].rstrip()
    after = text[end:].lstrip()
    before_lines = [ln.strip() for ln in before.splitlines() if ln.strip()]
    last_line = before_lines[-1] if before_lines else ''
    prev_line = before_lines[-2] if len(before_lines) >= 2 else ''
    next_line = after.splitlines()[0].strip() if after else ''
    penalty = 0
    if last_line.endswith(('？', '?', '……', '：', ':', '，', ',')):
        penalty += 450
    if last_line.startswith(('同样', '一方面', '首先', '不仅')):
        penalty += 420
    if next_line.startswith(CONNECTORS) or next_line in ('……', '...'):
        penalty += 420
    if len(next_line) <= 35 and next_line.endswith(('？', '?')) and not next_line.startswith(('“', '「', '"')):
        penalty += 380
    if last_line.startswith(('“', '「', '"')) and next_line.startswith(('“', '「', '"')):
        penalty += 380
    if next_line.startswith(('“', '「', '"')) and last_line.endswith(('道', '说', '问', '喊', '笑')):
        penalty += 480
    # Never sever an opening challenge/quote at the tail of a passage from the immediate reaction/speaker reveal in the next line
    is_last_quote = last_line.startswith(('“', '「', '"')) and last_line.endswith(('”', '」', '"'))
    next_head = next_line[:24]
    if is_last_quote and (
        any(cue in next_head for cue in SPEAKER_REACTION_CUES)
        or any(cue in prev_line[-18:] for cue in SPEAKER_INTRO_CUES)
    ):
        penalty += 520
    elif last_line.endswith(('”', '」', '"')) and next_line and not next_line.startswith(('“', '「', '"')):
        penalty -= 60
    if '\n\n' in text[max(start, end - 3):min(len(text), end + 2)]:
        penalty -= 120
    return distance + penalty


def passages(text, target=720):
    """Return contiguous source slices respecting paragraph and dialogue boundaries."""
    result = []
    start = 0
    para_breaks = re.compile(r'\n+')
    sent_breaks = re.compile(r'\n+|[。！？!?；;][”」’]?\s*')
    while start < len(text):
        if len(text) - start <= target + 180:
            end = len(text)
        else:
            lower, upper = start + target // 2, min(len(text), start + target + 180)
            endings = [match.end() for match in para_breaks.finditer(text, lower, upper)]
            if not endings:
                endings = [match.end() for match in sent_breaks.finditer(text, lower, upper)]
            end = min(endings, key=lambda offset: _split_score(text, start, offset, target)) if endings else start + target
        fragment = text[start:end]
        if fragment.strip():
            result.append({'index': len(result) + 1, 'text': fragment, 'charCount': len(fragment.strip())})
        start = end
    return result


def draft_shots(text):
    storyboard = []
    for portion in passages(text, target=215):
        evidence = portion['text'].strip()
        lines = [line.strip() for line in evidence.splitlines() if line.strip()]
        narration = next((line for line in lines if not line.startswith(('“', '「', '"'))), lines[0])
        quote = DIALOGUE.search(evidence)
        visual = re.split(r'[。！？!?；;]', narration, maxsplit=1)[0][:120].strip() or narration[:120]
        dialogue = (quote[1] or quote[2] or quote[3]) if quote else ''
        storyboard.append({
            'index': len(storyboard) + 1, 'source': evidence,
            'prompt': f'写实电影风，{media.SHOT_SECONDS}秒镜头。围绕这一原文描绘可见动作、人物神情和场景：{visual}。',
            'voiceType': 'dialogue' if dialogue else 'narration',
            'dialogue': dialogue,
            'tone': '',
            'narration': '' if dialogue else visual[:28],
            'characterId': '',
            'duration': media.SHOT_SECONDS,
        })
    return storyboard


class ChapterLibrary:
    def __init__(self, connect, get_source, novel_directory, characters=None):
        self.connect = connect
        self.get_source = get_source
        self.novel_directory = novel_directory
        self.characters = characters
        self.lock = Lock()
        self.agent = None
        with closing(connect()) as db, db:
            db.executescript("""
                CREATE TABLE IF NOT EXISTS chapter_imports (
                    novel_id TEXT PRIMARY KEY REFERENCES novels(id),
                    status TEXT NOT NULL, message TEXT
                );
                CREATE TABLE IF NOT EXISTS chapters (
                    novel_id TEXT NOT NULL REFERENCES novels(id), number INTEGER NOT NULL,
                    label TEXT, title TEXT NOT NULL, body TEXT NOT NULL, char_count INTEGER NOT NULL,
                    PRIMARY KEY (novel_id, number)
                );
                CREATE TABLE IF NOT EXISTS chapter_drafts (
                    novel_id TEXT NOT NULL, chapter INTEGER NOT NULL, passage INTEGER NOT NULL,
                    storyboard TEXT NOT NULL, reviewed INTEGER NOT NULL DEFAULT 0,
                    PRIMARY KEY (novel_id, chapter, passage),
                    FOREIGN KEY (novel_id, chapter) REFERENCES chapters(novel_id, number)
                );
                CREATE TABLE IF NOT EXISTS storyboard_tasks (
                    id TEXT PRIMARY KEY,
                    novel_id TEXT NOT NULL REFERENCES novels(id),
                    chapter INTEGER NOT NULL,
                    passage INTEGER NOT NULL,
                    model TEXT,
                    status TEXT NOT NULL,
                    shot_count INTEGER DEFAULT 0,
                    duration_ms INTEGER DEFAULT 0,
                    error_message TEXT,
                    error_detail TEXT,
                    created TEXT NOT NULL
                );
            """)

    def list_tasks(self, novel_id, limit=30):
        with closing(self.connect()) as db:
            rows = db.execute(
                'SELECT id, chapter, passage, model, status, shot_count AS shotCount, '
                'duration_ms AS durationMs, error_message AS errorMessage, error_detail AS errorDetail, created '
                'FROM storyboard_tasks WHERE novel_id = ? ORDER BY created DESC LIMIT ?',
                (novel_id, limit),
            ).fetchall()
        tasks = []
        for row in rows:
            item = dict(row)
            item['errorDetail'] = json.loads(item['errorDetail']) if item['errorDetail'] else None
            tasks.append(item)
        return tasks

    def _log_task_start(self, novel_id, chapter, passage, model):
        task_id = uuid4().hex[:16]
        now = datetime.now(timezone.utc).isoformat()
        with closing(self.connect()) as db, db:
            db.execute(
                'INSERT INTO storyboard_tasks VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)',
                (task_id, novel_id, chapter, passage, model or 'rule', 'running', 0, 0, None, None, now),
            )
        return task_id

    def _log_task_finish(self, task_id, status, shot_count=0, duration_ms=0, error_message=None, error_detail=None):
        encoded_detail = json.dumps(error_detail, ensure_ascii=False) if error_detail else None
        with closing(self.connect()) as db, db:
            db.execute(
                'UPDATE storyboard_tasks SET status = ?, shot_count = ?, duration_ms = ?, '
                'error_message = ?, error_detail = ? WHERE id = ?',
                (status, shot_count, duration_ms, error_message, encoded_detail, task_id),
            )

    def status(self, novel_id):
        with closing(self.connect()) as db:
            existing = db.execute('SELECT * FROM chapter_imports WHERE novel_id = ?', (novel_id,)).fetchone()
        if existing:
            return {'status': existing['status'], 'message': existing['message']}
        return {'status': 'pending', 'message': None}

    def prepare(self, novel_id, retry=False):
        with self.lock:
            status = self.status(novel_id)['status']
            if status != 'pending' and not (status == 'error' and retry):
                return
            source = self.get_source(novel_id)
            if not source:
                return
            rows, message = [], None
            try:
                text = read_text(source[0])
                if len(text) > MAX_EXTRACTED:
                    raise ChapterError('原稿正文太长，请拆成多份后导入。')
                split = split_chapters(text)
                rows = [(novel_id, number, label, title, body, len(body))
                        for number, (label, title, body) in enumerate(split, 1)]
            except (ChapterError, OSError) as error:
                message = str(error) if isinstance(error, ChapterError) else '原稿文件无法读取，请检查本地存储。'
            with closing(self.connect()) as db, db:
                if rows:
                    db.executemany('INSERT INTO chapters VALUES (?, ?, ?, ?, ?, ?)', rows)
                db.execute('INSERT OR REPLACE INTO chapter_imports VALUES (?, ?, ?)',
                           (novel_id, 'error' if message else 'ready', message))

    def video_directory(self, novel_id, number):
        return self.novel_directory(novel_id) / 'passage_videos' / str(number)

    def video_path(self, novel_id, number, passage):
        return self.video_directory(novel_id, number) / f'{passage}.mp4'

    def chapter_video_path(self, novel_id, number):
        return self.video_directory(novel_id, number) / 'chapter.mp4'

    @staticmethod
    def chapter_video_url(novel_id, number):
        return f'/api/novels/{novel_id}/chapters/{number}/video'

    def completed_passages(self, novel_id, number, count):
        directory = self.video_directory(novel_id, number)
        return {int(path.stem) for path in directory.glob('*.mp4')
                if re.fullmatch(r'[1-9][0-9]{0,5}', path.stem) and int(path.stem) <= count and path.is_file()}

    def listing(self, novel_id):
        with closing(self.connect()) as db:
            rows = db.execute('SELECT number, label, title, body, char_count AS charCount FROM chapters '
                              'WHERE novel_id = ? ORDER BY number', (novel_id,)).fetchall()
        chapters = []
        for row in rows:
            item = dict(row)
            count = len(passages(item.pop('body')))
            item.update(passageCount=count, completedCount=len(self.completed_passages(novel_id, item['number'], count)))
            chapters.append(item)
        return {**self.status(novel_id), 'chapters': chapters, 'shotSeconds': media.SHOT_SECONDS}

    def _has_rework_clip(self, novel_id, number, passage):
        gen_dir = self.video_directory(novel_id, number) / '.generation' / str(passage)
        job_path = gen_dir / 'job.json'
        if not job_path.is_file():
            return False
        try:
            shots = json.loads(job_path.read_text(encoding='utf-8')).get('shots') or []
        except (OSError, ValueError):
            return False
        return bool(shots) and all((gen_dir / f'shot-{idx:02}.mp4').is_file() for idx in range(1, len(shots) + 1))

    def detail(self, novel_id, number):
        with closing(self.connect()) as db:
            row = db.execute('SELECT number, label, title, body, char_count AS charCount FROM chapters '
                             'WHERE novel_id = ? AND number = ?', (novel_id, number)).fetchone()
            draft_rows = db.execute('SELECT passage, reviewed FROM chapter_drafts WHERE novel_id = ? AND chapter = ?',
                                    (novel_id, number)).fetchall()
        if row is None:
            return None
        states = {item['passage']: ('reviewed' if item['reviewed'] else 'draft') for item in draft_rows}
        pieces = passages(row['body'])
        completed = self.completed_passages(novel_id, number, len(pieces))
        for piece in pieces:
            index = piece['index']
            piece.update(
                draftStatus=states.get(index),
                videoUrl=self.video_url(novel_id, number, index) if index in completed else None,
                reworkClipId=f'p{number}-{index}' if self._has_rework_clip(novel_id, number, index) else None,
            )
        chapter_video = self.chapter_video_path(novel_id, number)
        return {
            **dict(row),
            'passages': pieces,
            'passageCount': len(pieces),
            'completedCount': len(completed),
            'shotSeconds': media.SHOT_SECONDS,
            'chapterVideoUrl': self.chapter_video_url(novel_id, number) if chapter_video.is_file() else None,
        }

    @staticmethod
    def _probe_duration(path):
        try:
            return round(float(media.probe(path, 'format=duration').get('format', {}).get('duration', 0) or 0), 2)
        except Exception:
            return None

    def video_catalog(self, novel_id, only_ready=False):
        """Return hierarchical novel -> chapter -> passage video index for binge watching."""
        with closing(self.connect()) as db:
            rows = db.execute(
                'SELECT number, label, title, body, char_count AS charCount FROM chapters '
                'WHERE novel_id = ? ORDER BY number', (novel_id,),
            ).fetchall()
        episodes, ready_chapters = [], 0
        for row in rows:
            num = row['number']
            pieces = passages(row['body'])
            completed = self.completed_passages(novel_id, num, len(pieces))
            chapter_mp4 = self.chapter_video_path(novel_id, num)
            has_chapter = chapter_mp4.is_file()
            if only_ready and not has_chapter and not completed:
                continue
            if has_chapter:
                ready_chapters += 1
            passage_items = []
            if completed:
                for idx in range(1, len(pieces) + 1):
                    if idx not in completed:
                        continue
                    p_path = self.video_path(novel_id, num, idx)
                    passage_items.append({
                        'index': idx,
                        'title': f'第 {idx} 片段',
                        'videoUrl': self.video_url(novel_id, num, idx),
                        'reworkClipId': f'p{num}-{idx}' if self._has_rework_clip(novel_id, num, idx) else None,
                        'durationSeconds': self._probe_duration(p_path),
                        'sizeBytes': p_path.stat().st_size if p_path.is_file() else 0,
                    })
            st = chapter_mp4.stat() if has_chapter else None
            episodes.append({
                'chapter': num,
                'label': row['label'] or f'第{num}章',
                'title': row['title'],
                'charCount': row['charCount'],
                'ready': has_chapter,
                'passageCount': len(pieces),
                'completedCount': len(completed),
                'chapterVideoUrl': self.chapter_video_url(novel_id, num) if has_chapter else None,
                'playUrl': f'/api/novels/{novel_id}/videos/{num}' if has_chapter else None,
                'durationSeconds': self._probe_duration(chapter_mp4) if has_chapter else None,
                'sizeBytes': st.st_size if st else 0,
                'updatedAt': datetime.fromtimestamp(st.st_mtime, timezone.utc).isoformat() if st else None,
                'passages': passage_items,
            })
        return {
            'totalChapters': len(rows),
            'readyChapters': ready_chapters,
            'chapters': episodes,
        }

    @staticmethod
    def video_url(novel_id, number, passage):
        return f'/api/novels/{novel_id}/chapters/{number}/passages/{passage}/video'

    def scenes_directory(self, novel_id):
        return self.novel_directory(novel_id) / 'scenes'

    def list_scenes(self, novel_id):
        folder = self.scenes_directory(novel_id)
        if not folder.is_dir():
            return []
        items = []
        for path in sorted(folder.iterdir(), key=lambda p: p.name.lower()):
            if not path.is_file() or path.suffix.lower() not in ('.png', '.jpg', '.jpeg', '.webp'):
                continue
            st = path.stat()
            items.append({
                'id': path.stem,
                'filename': path.name,
                'imageUrl': f'/api/novels/{novel_id}/scenes/{path.name}',
                'sizeBytes': st.st_size,
                'updatedAt': datetime.fromtimestamp(st.st_mtime, timezone.utc).isoformat(),
            })
        return items

    def assets_summary(self, novel_id):
        scenes = self.list_scenes(novel_id)
        chars = self.characters.list_for(novel_id) if self.characters else []
        voices = [
            {
                'id': c['id'],
                'name': c['name'],
                'voiceRefUrl': c['voiceRefUrl'],
            }
            for c in chars if c.get('hasVoiceRef')
        ]
        return {
            'novelId': novel_id,
            'scenes': scenes,
            'characters': chars,
            'voices': voices,
            'sceneCount': len(scenes),
            'characterCount': len(chars),
            'voiceRefCount': len(voices),
        }

    def save_video(self, novel_id, number, passage, size, stream):
        detail = self.detail(novel_id, number)
        if detail is None or not 1 <= passage <= detail['passageCount']:
            return None
        path = self.video_path(novel_id, number, passage)
        if path.is_file():
            raise ChapterError('这个片段已经关联了成片。')
        if not 0 < size <= MAX_VIDEO_BYTES:
            raise ChapterError('请上传 256 MB 以内的非空 MP4 成片。')
        path.parent.mkdir(parents=True, exist_ok=True)
        partial = path.with_name(f'.{path.stem}-{uuid4().hex}.part')
        try:
            with partial.open('xb') as output:
                header = stream.read(min(size, 12))
                if len(header) < 12 or header[4:8] != b'ftyp' or header[8:12] == b'qt  ':
                    raise ChapterError('请选择可播放的 MP4 成片。')
                output.write(header)
                remaining = size - len(header)
                while remaining:
                    chunk = stream.read(min(remaining, 256 * 1024))
                    if not chunk:
                        raise ChapterError('成片没有完整上传，请重试。')
                    output.write(chunk)
                    remaining -= len(chunk)
            try:
                info = media.probe(partial, 'format=duration:stream=codec_type:stream_disposition=attached_pic',
                                   input_format='mov')
                duration = float(info.get('format', {}).get('duration', 0))
                has_video = any(item.get('codec_type') == 'video' and not item.get('disposition', {}).get('attached_pic')
                                for item in info.get('streams', []))
                if not has_video or not math.isfinite(duration) or duration <= 0:
                    raise ValueError
            except (CalledProcessError, ValueError, TypeError) as error:
                raise ChapterError('上传的 MP4 缺少有效的视频轨道，请检查成片。') from error
            with self.lock:
                if path.is_file():
                    raise ChapterError('这个片段已经关联了成片。')
                partial.replace(path)
        finally:
            partial.unlink(missing_ok=True)
        store = storage.default_store()
        store.put_file_async(store.key_for_passage_video(novel_id, number, passage), path, 'video/mp4')
        return {'videoUrl': self.video_url(novel_id, number, passage)}

    def delete_video(self, novel_id, number, passage):
        detail = self.detail(novel_id, number)
        if detail is None or not 1 <= passage <= detail['passageCount']:
            return None
        with self.lock:
            self.video_path(novel_id, number, passage).unlink(missing_ok=True)
            self.chapter_video_path(novel_id, number).unlink(missing_ok=True)
            gen_dir = self.video_directory(novel_id, number) / '.generation' / str(passage)
            if gen_dir.exists():
                shutil.rmtree(gen_dir, ignore_errors=True)
        return {'ok': True}

    def previous_passage(self, novel_id, number, passage):
        if passage > 1:
            return number, passage - 1
        previous = self.detail(novel_id, number - 1) if number > 1 else None
        return (number - 1, previous['passageCount']) if previous and previous['passageCount'] else None

    def read_draft(self, key):
        with closing(self.connect()) as db:
            return db.execute('SELECT storyboard, reviewed FROM chapter_drafts '
                              'WHERE novel_id = ? AND chapter = ? AND passage = ?', key).fetchone()

    @staticmethod
    def unpack_draft(row):
        if row is None:
            return {'shots': [], 'reviewed': False, 'origin': None}
        data = json.loads(row['storyboard'])
        if isinstance(data, list):
            data = {'shots': data, 'origin': 'rule'}
        for index, shot in enumerate(data['shots']):
            shot.setdefault('transition', 'continue' if index else 'cut')
            shot.setdefault('characterId', '')
            shot.setdefault('scene', '')
            shot.setdefault('tone', '')
            shot.setdefault('narration', '')
            shot.setdefault('voiceType', 'dialogue' if (shot.get('dialogue') or '').strip() else 'narration')
            shot.setdefault('duration', media.SHOT_SECONDS)
        return {**data, 'reviewed': bool(row['reviewed'])}

    def draft_context(self, novel_id, number, passage, detail, existing):
        pieces = detail['passages']
        earlier = self.previous_passage(novel_id, number, passage)
        previous, previous_shots, has_previous_video = '', [], False
        if earlier:
            prev_number, prev_passage = earlier
            prev_chapter = detail if prev_number == number else self.detail(novel_id, prev_number)
            previous = prev_chapter['passages'][prev_passage - 1]['text']
            prior = self.unpack_draft(self.read_draft((novel_id, prev_number, prev_passage)))
            if prior['shots']:
                previous_shots = [
                    {key: shot.get(key, '') for key in ('prompt', 'dialogue', 'characterId', 'scene', 'sceneId')}
                    for shot in prior['shots'][-2:]
                ]
            has_previous_video = self.video_path(novel_id, prev_number, prev_passage).is_file()
        next_chapter = detail if passage < len(pieces) else self.detail(novel_id, number + 1)
        next_index = passage if next_chapter is detail else 0
        following = next_chapter['passages'][next_index]['text'] if next_chapter and next_chapter['passages'] else ''
        characters = self.characters.prompt_entries(novel_id) if self.characters else []
        existing_scenes = [s['id'] for s in self.list_scenes(novel_id)]
        return {'chapter': detail['title'], 'passage': passage,
                'previous': previous, 'current': pieces[passage - 1]['text'], 'following': following,
                'previousApprovedShots': previous_shots, 'hasPreviousVideo': has_previous_video,
                'characters': characters, 'existingScenes': existing_scenes,
                'existingDraft': [{key: shot[key] for key in ('source', 'prompt', 'dialogue')}
                                  for shot in existing['shots']]}

    def draft(self, novel_id, number, passage, action, edits=None):
        detail = self.detail(novel_id, number)
        if detail is None or not 1 <= passage <= detail['passageCount']:
            return None
        key = novel_id, number, passage
        row = self.read_draft(key)
        draft = self.unpack_draft(row)
        if action == 'get' or (action == 'generate' and row is not None):
            return draft
        if action == 'review':
            if not isinstance(edits, list) or not row or len(edits) != len(draft['shots']):
                raise ChapterError('提交的镜头与草稿不一致，请刷新后再审核。')
            valid_chars = {item['id'] for item in self.characters.prompt_entries(novel_id)} if self.characters else set()
            for shot, edit in zip(draft['shots'], edits):
                if not isinstance(edit, dict) or edit.get('index') != shot['index']:
                    raise ChapterError('提交的镜头编号无效。')
                prev_prompt = shot.get('prompt', '')
                prev_dialogue = shot.get('dialogue', '')
                for field, maximum in (('prompt', 2000), ('dialogue', 200)):
                    value = edit.get(field)
                    if not isinstance(value, str) or len(value.strip()) > maximum or (field == 'prompt' and not value.strip()):
                        raise ChapterError('每个镜头需要填写提示词，台词最多 200 字。')
                    shot[field] = value.strip()
                if 'h3Prompt' in edit and isinstance(edit.get('h3Prompt'), str):
                    clean_h3 = edit['h3Prompt'].strip()[:4000]
                    if clean_h3:
                        shot['h3Prompt'] = clean_h3
                    else:
                        shot.pop('h3Prompt', None)
                elif shot['prompt'] != prev_prompt or shot['dialogue'] != prev_dialogue:
                    shot.pop('h3Prompt', None)
                transition = edit.get('transition', shot['transition'])
                if transition not in TRANSITIONS:
                    raise ChapterError('请选择正确的接镜方式。')
                shot['transition'] = transition
                char_id = edit.get('characterId', shot.get('characterId', ''))
                if not isinstance(char_id, str) or (char_id and char_id not in valid_chars):
                    raise ChapterError('所选角色参考不存在，请刷新后重试。')
                shot['characterId'] = char_id
                scene = edit.get('scene', shot.get('scene', ''))
                if not isinstance(scene, str) or len(scene.strip()) > 200:
                    raise ChapterError('统一场景描述最多 200 字。')
                shot['scene'] = scene.strip()
                if 'sceneId' in edit and isinstance(edit.get('sceneId'), str):
                    clean_sid = re.sub(r'[^a-zA-Z0-9_-]+', '', edit['sceneId'].strip())[:48]
                    if clean_sid:
                        shot['sceneId'] = clean_sid
                    else:
                        shot.pop('sceneId', None)
                tone = edit.get('tone', shot.get('tone', ''))
                if not isinstance(tone, str) or len(tone.strip()) > 80:
                    raise ChapterError('说话语气最多 80 字。')
                narration = edit.get('narration', shot.get('narration', ''))
                if not isinstance(narration, str) or len(narration.strip()) > 120:
                    raise ChapterError('旁白解说最多 120 字。')
                shot['narration'] = '' if shot['dialogue'] else narration.strip()
                voice_type = edit.get('voiceType', shot.get('voiceType', 'dialogue' if shot['dialogue'] else 'narration'))
                if voice_type not in VOICE_TYPES:
                    raise ChapterError('请选择正确的声道类型（人物对白、主角内心独白或旁白）。')
                shot['voiceType'] = 'dialogue' if shot['dialogue'] else ('inner' if voice_type == 'inner' else 'narration')
                raw_dur = edit.get('duration', shot.get('duration', media.SHOT_SECONDS))
                if not isinstance(raw_dur, (int, float)) or isinstance(raw_dur, bool):
                    raise ChapterError('镜头时长需要是数字。')
                shot['duration'] = max(media.MIN_SHOT_SECONDS, min(media.MAX_SHOT_SECONDS, int(round(raw_dur))))
                shot['tone'] = tone.strip() if (shot['dialogue'] or shot['narration']) else ''
            draft['reviewed'] = True
        else:
            if action == 'regenerate' and not self.agent:
                raise ChapterError('请先配置分镜模型，再重新生成。')
            text = detail['passages'][passage - 1]['text']
            model_name = self.agent.model if self.agent else 'rule'
            task_id = self._log_task_start(novel_id, number, passage, model_name)
            t0 = time.monotonic()
            if self.agent:
                try:
                    ctx = self.draft_context(novel_id, number, passage, detail, draft)
                    if hasattr(self.agent, 'generate_bundle'):
                        bundle = self.agent.generate_bundle(ctx)
                        shots = bundle['shots']
                        scenes = bundle.get('scenes') or []
                        new_chars = bundle.get('newCharacters') or []
                    else:
                        shots = self.agent.generate(ctx)
                        scenes, new_chars = [], []
                except StoryboardError as error:
                    duration_ms = round((time.monotonic() - t0) * 1000)
                    self._log_task_finish(task_id, 'error', 0, duration_ms, str(error), error.detail)
                    raise ChapterError(str(error)) from error
                if new_chars and self.characters and hasattr(self.characters, 'ensure'):
                    for nc in new_chars:
                        self.characters.ensure(novel_id, nc.get('id'), nc.get('name'), nc.get('appearance'))
                draft = {'shots': shots, 'origin': 'agent', 'reviewed': False}
                if scenes:
                    draft['scenes'] = scenes
                if new_chars:
                    draft['newCharacters'] = new_chars
            else:
                shots = draft_shots(text)
                for index, shot in enumerate(shots):
                    shot['transition'] = 'continue' if index else 'cut'
                draft = {'shots': shots, 'origin': 'rule', 'reviewed': False}
            duration_ms = round((time.monotonic() - t0) * 1000)
            self._log_task_finish(task_id, 'success', len(shots), duration_ms)
        payload = {name: draft[name] for name in ('shots', 'origin', 'scenes', 'newCharacters') if name in draft}
        encoded = json.dumps(payload, ensure_ascii=False)
        with self.lock, closing(self.connect()) as db, db:
            if self.read_draft(key) != row:
                raise ChapterError('这份分镜刚刚已更新，请重新打开当前片段。')
            db.execute('INSERT INTO chapter_drafts VALUES (?, ?, ?, ?, ?) '
                       'ON CONFLICT(novel_id, chapter, passage) DO UPDATE '
                       'SET storyboard = excluded.storyboard, reviewed = excluded.reviewed',
                       (*key, encoded, int(draft['reviewed'])))
        return draft
