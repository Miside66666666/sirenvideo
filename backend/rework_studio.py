"""Per-passage single-shot rework studio connecting generated chapters to the NLE workbench."""
import json
import math
import re
import secrets
import shutil
import traceback
from contextlib import nullcontext
from datetime import datetime, timezone
from pathlib import Path
from threading import RLock
from uuid import uuid4

import fonts
import media
from catalog import ID_PATTERN
from idempotency import build_fingerprint
from passage_video import assemble_shots, maybe_assemble_chapter

ACTIVE = {'queued', 'running'}
PASSAGE_CLIP_RE = re.compile(r'^p([0-9]{1,6})-([0-9]{1,6})$')
PASSAGE_MEDIA_RE = re.compile(
    rf'^/media/passages/({ID_PATTERN})/([0-9]{{1,6}})/([0-9]{{1,6}})/'
    r'(shot-[0-9]{2}\.mp4|posters/shot_[0-9]{3}\.jpg|rework/[0-9a-f]{32}/preview\.mp4)$'
)


class ApiError(Exception):
    def __init__(self, message, status=400):
        super().__init__(message)
        self.status = status


def shot_name(index):
    return f'shot_{index:03d}'


def validate_edit(data, max_duration=None):
    limit = float(max_duration or media.SHOT_SECONDS)
    if not isinstance(data, dict):
        raise ApiError('请提交有效的返工参数。')
    kind, audio = data.get('kind'), data.get('audio')
    if kind not in ('video', 'post', 'patch') or audio not in ('keep', 'mute'):
        raise ApiError('请选择返工方式和音轨处理方式。')
    quality = data.get('quality', 'fast')
    if quality not in ('fast', 'high'):
        raise ApiError('采样质量可选 fast 或 high。')
    idem = data.get('idempotencyKey')
    if idem is not None and (not isinstance(idem, str) or len(idem.strip()) > 80):
        raise ApiError('幂等键格式无效。')
    prompt = data.get('prompt')
    if not isinstance(prompt, str) or not 1 <= len(prompt.strip()) <= 3500:
        raise ApiError('画面提示词需要 1 到 3500 个字符。')
    captions = data.get('captions', [])
    if not isinstance(captions, list) or len(captions) > 12:
        raise ApiError('一个镜头最多可以添加 12 条字幕。')
    clean = []
    for cue in captions:
        if not isinstance(cue, dict):
            raise ApiError('字幕格式有误。')
        start, end, text = (cue.get(key) for key in ('start', 'end', 'text'))
        numeric = all(type(n) in (int, float) and 0 <= n <= limit and math.isfinite(n) for n in (start, end))
        if not numeric or start >= end or not isinstance(text, str) or not 1 <= len(text.strip()) <= 150:
            raise ApiError(f'字幕需有文字，时间需在 0 到 {int(limit)} 秒内，且结束晚于开始。')
        clean.append({'start': start, 'end': end, 'text': text.strip()})
    clean.sort(key=lambda cue: cue['start'])
    if any(left['end'] > right['start'] for left, right in zip(clean, clean[1:])):
        raise ApiError('字幕的时间段有重叠。')
    result = {
        'kind': kind, 'audio': audio, 'prompt': prompt.strip(), 'captions': clean,
        'quality': quality, 'idempotencyKey': idem.strip() if isinstance(idem, str) and idem.strip() else None,
    }
    raw_h3 = data.get('h3Prompt')
    if isinstance(raw_h3, str) and raw_h3.strip():
        result['h3Prompt'] = raw_h3.strip()[:4000]
    raw_dur = data.get('duration')
    if isinstance(raw_dur, (int, float)) and not isinstance(raw_dur, bool) and math.isfinite(raw_dur):
        result['duration'] = max(media.MIN_SHOT_SECONDS, min(media.MAX_SHOT_SECONDS, int(round(raw_dur))))
    if kind == 'patch':
        patch_mode = data.get('patchMode', 'blend')
        if patch_mode not in ('fl2v', 'blend'):
            raise ApiError('请选择局部补拍方式（首尾帧区间补拍或坏帧本地平滑修复）。')
        p_start, p_end = data.get('patchStart'), data.get('patchEnd')
        if (type(p_start) not in (int, float) or type(p_end) not in (int, float)
                or not (math.isfinite(p_start) and math.isfinite(p_end))
                or not (0 <= p_start < p_end <= limit) or (p_end - p_start) < 0.1):
            raise ApiError(f'补拍区间需在 0 到 {int(limit)} 秒内，且至少 0.1 秒。')
        result.update(patchMode=patch_mode, patchStart=round(float(p_start), 2), patchEnd=round(float(p_end), 2))
    return result


def render_local(source, target, captions, mute, zoom=False, narration_file=None, duration=None):
    probe = media.probe(source, 'format=duration:stream=codec_type,width,height,duration')
    size = next(item for item in probe['streams'] if item['codec_type'] == 'video')
    width, height = size['width'], size['height']
    try:
        src_dur = float(probe.get('format', {}).get('duration') or 0)
    except (TypeError, ValueError):
        src_dur = 0.0
    sec = max(float(duration or media.SHOT_SECONDS), src_dur) if src_dur > 0 else float(duration or media.SHOT_SECONDS)
    filters = ['fps=24', 'format=yuv420p']
    if zoom:
        filters.append(f'crop=trunc(iw*0.92/2)*2:trunc(ih*0.92/2)*2,scale={width}:{height}')
    if captions:
        media.write_ass(target.parent / 'caption.ass', captions, width, height)
        filters.append(fonts.ass_filter('caption.ass'))
    arguments = ['-y', '-i', str(source.resolve())]
    has_audio = any(item['codec_type'] == 'audio' for item in probe['streams'])
    if narration_file and Path(narration_file).is_file() and not mute:
        tts_dur = float(media.probe(narration_file, 'format=duration').get('format', {}).get('duration', 0) or 0)
        max_tts = max(1.0, sec - 0.45)
        tempo = f'atempo={min(1.8, tts_dur / max_tts):.3f},' if tts_dur > max_tts + 0.05 else ''
        arguments += [
            '-i', str(Path(narration_file).resolve()),
            '-filter_complex', f'[1:a:0]aformat=sample_rates=48000:channel_layouts=stereo,{tempo}adelay=150|150,apad[aout]',
            '-map', '0:v:0', '-map', '[aout]',
        ]
    elif mute or not has_audio:
        arguments += ['-f', 'lavfi', '-i', 'anullsrc=r=48000:cl=stereo', '-map', '0:v:0', '-map', '1:a:0']
    else:
        arguments += ['-map', '0:v:0', '-map', '0:a:0', '-af', 'apad']
    temporary = target.with_suffix('.part.mp4')
    media.ffmpeg(*arguments, '-vf', ','.join(filters), '-t', f'{sec:g}', '-c:v', 'libx264',
                 '-threads', '2', '-preset', 'fast', '-crf', '19', '-c:a', 'aac',
                 '-movflags', '+faststart', temporary.name, cwd=target.parent)
    temporary.replace(target)


class PassageClipStudio:
    """Manage single-shot rework and instant republishing for any generated passage."""

    def __init__(self, chapters, sample, worker, comfy_url=None, ledger=None, comfy_pool=None):
        self.chapters = chapters
        self.sample = sample
        self.worker = worker
        self.comfy_url = comfy_url
        self.comfy_pool = comfy_pool
        self.ledger = ledger
        self.lock = RLock()
        self.active = set()

    def _has_comfy(self):
        return bool(self.comfy_pool.enabled) if self.comfy_pool else bool(self.comfy_url)

    @staticmethod
    def parse_clip_id(clip_id):
        match = PASSAGE_CLIP_RE.fullmatch(clip_id or '')
        return (int(match[1]), int(match[2])) if match else None

    def _gen_dir(self, key):
        novel_id, chapter, passage = key
        return self.chapters.video_directory(novel_id, chapter) / '.generation' / str(passage)

    def has_clip(self, novel_id, chapter, passage):
        gen_dir = self._gen_dir((novel_id, chapter, passage))
        job_path = gen_dir / 'job.json'
        if not job_path.is_file():
            return False
        try:
            job_data = json.loads(job_path.read_text(encoding='utf-8'))
        except (OSError, ValueError):
            return False
        shots = job_data.get('shots') or []
        return bool(shots) and all((gen_dir / f'shot-{idx:02}.mp4').is_file() for idx in range(1, len(shots) + 1))

    def _state_path(self, gen_dir):
        return gen_dir / 'rework' / 'state.json'

    def _load(self, key):
        gen_dir = self._gen_dir(key)
        job_path = gen_dir / 'job.json'
        if not job_path.is_file():
            raise ApiError('找不到该片段的镜头工程，请先生成片段视频。', 404)
        job_data = json.loads(job_path.read_text(encoding='utf-8'))
        shots = job_data.get('shots') or []
        if not shots or not all((gen_dir / f'shot-{idx:02}.mp4').is_file() for idx in range(1, len(shots) + 1)):
            raise ApiError('该片段尚未完成全部基础镜头生成。', 404)
        state_path = self._state_path(gen_dir)
        if state_path.is_file():
            state = json.loads(state_path.read_text(encoding='utf-8'))
        else:
            state = {'approved': {}, 'stale': [], 'jobs': {}}
        changed = False
        for job_id, job in state['jobs'].items():
            if job.get('status') in ACTIVE and (key, job_id) not in self.active:
                job['status'] = 'failed'
                job['message'] = '服务已重启，请点继续生成恢复该任务。'
                changed = True
        if changed:
            self._save_state(gen_dir, state)
        return gen_dir, job_data, state

    def _save_state(self, gen_dir, state):
        rework_dir = gen_dir / 'rework'
        rework_dir.mkdir(parents=True, exist_ok=True)
        pending = rework_dir / 'state.tmp'
        pending.write_text(json.dumps(state, ensure_ascii=False, indent=2), encoding='utf-8')
        pending.replace(self._state_path(gen_dir))

    def _ensure_poster(self, gen_dir, index):
        posters = gen_dir / 'posters'
        posters.mkdir(parents=True, exist_ok=True)
        poster = posters / f'shot_{index:03d}.jpg'
        if not poster.is_file():
            source = gen_dir / f'shot-{index:02}.mp4'
            pending = poster.with_name(f'shot_{index:03d}.part.jpg')
            media.ffmpeg('-y', '-ss', '0.15', '-i', str(source), '-frames:v', '1', '-q:v', '3', str(pending))
            pending.replace(poster)
        return poster

    def _char_name(self, novel_id, char_id):
        if not char_id or not self.chapters.characters:
            return ''
        info = self.chapters.characters.get(novel_id, char_id)
        return info['name'] if info else ''

    def _anchor_info(self, key, job_data, shot, index):
        if shot.get('transition') == 'continue' and (index > 1 or job_data.get('previous')):
            same_char = True
            if index > 1:
                same_char = (job_data['shots'][index - 2].get('characterId', '') == shot.get('characterId', ''))
            if same_char:
                return 'previous', '上一镜尾帧'
        char_id = shot.get('characterId') or ''
        if char_id and self.chapters.characters:
            ref = self.chapters.characters.image_path(key[0], char_id)
            if ref and ref.is_file():
                name = self._char_name(key[0], char_id) or char_id
                return char_id, f'{name} 参考图'
        return 'cut', '独立起镜'

    @staticmethod
    def _public_job(key, job):
        novel_id, chapter, passage = key
        url = (f'/media/passages/{novel_id}/{chapter}/{passage}/rework/{job["id"]}/preview.mp4'
               if job['status'] == 'ready' else None)
        return {
            'id': job['id'], 'number': job['number'], 'status': job['status'],
            'progress': job['progress'], 'message': job['message'], 'created': job['created'],
            'kind': job['kind'], 'audio': job['audio'], 'prompt': job['prompt'],
            'captions': job['captions'], 'quality': job.get('quality', 'fast'),
            'patchMode': job.get('patchMode'), 'patchStart': job.get('patchStart'),
            'patchEnd': job.get('patchEnd'), 'reused': bool(job.get('reused')),
            'provider': bool(job.get('provider')),
            'duration': job.get('duration'),
            'video': url,
            'url': url,
        }

    def _clip_seconds(self, gen_dir, job_data):
        if job_data.get('shotSeconds'):
            return int(job_data['shotSeconds'])
        first = gen_dir / 'shot-01.mp4'
        if first.is_file():
            try:
                dur = float(media.probe(first, 'format=duration').get('format', {}).get('duration', 0) or 0)
                if dur >= 8.0:
                    return 10
            except Exception:
                pass
        return 5

    def overview(self, key):
        with self.lock:
            gen_dir, job_data, state = self._load(key)
        novel_id, chapter, passage = key
        sec = self._clip_seconds(gen_dir, job_data)
        prefix = f'/media/passages/{novel_id}/{chapter}/{passage}'
        items = []
        for index, shot in enumerate(job_data['shots'], 1):
            self._ensure_poster(gen_dir, index)
            char_id = shot.get('characterId') or ''
            char_name = self._char_name(novel_id, char_id)
            anchor, anchor_label = self._anchor_info(key, job_data, shot, index)
            dialogue = (shot.get('dialogue') or '').strip()
            narration = '' if dialogue else (shot.get('narration') or '').strip()
            subtitle = dialogue or narration
            shot_sec = int(shot.get('duration') or sec)
            default_captions = [{'start': 0.15, 'end': round(shot_sec - 0.15, 2), 'text': subtitle}] if subtitle else []
            versions = [
                self._public_job(key, job)
                for job in sorted(state['jobs'].values(), key=lambda item: item['number'], reverse=True)
                if job['shot'] == index
            ]
            items.append({
                'id': index,
                'duration': shot_sec,
                'title': f'镜头 {index}' + (f' · {char_name}' if char_name else ''),
                'visual': shot.get('prompt', ''),
                'dialogue': subtitle,
                'role': char_id,
                'anchor': anchor,
                'anchorLabel': anchor_label,
                'poster': f'{prefix}/posters/shot_{index:03d}.jpg',
                'original': f'{prefix}/shot-{index:02}.mp4',
                'captions': default_captions,
                'approved': state['approved'].get(str(index)),
                'needsReview': str(index) in state['stale'],
                'versions': versions,
            })
        return {'shots': items, 'shotSeconds': sec, 'mode': 'comfy' if self._has_comfy() else 'demo'}

    def _raw(self, gen_dir, state, index, version_id):
        if version_id:
            source = gen_dir / 'rework' / version_id / 'source.mp4'
            if source.is_file():
                return source
        return gen_dir / f'shot-{index:02}.mp4'

    def schedule(self, key, index, data):
        with self.lock:
            gen_dir, job_data, state = self._load(key)
            sec = self._clip_seconds(gen_dir, job_data)
            edit = validate_edit(data, max_duration=sec)
            if not 1 <= index <= len(job_data['shots']):
                raise ApiError('找不到这个镜头。', 404)
            if edit.get('idempotencyKey'):
                existing = next(
                    (j for j in state['jobs'].values()
                     if j['shot'] == index and j.get('idempotencyKey') == edit['idempotencyKey']),
                    None,
                )
                if existing:
                    return self._public_job(key, existing)
            if any(j['shot'] == index and j['status'] in ACTIVE for j in state['jobs'].values()):
                raise ApiError('这个镜头已有任务在处理。', 409)
            shot = job_data['shots'][index - 1]
            anchor, _ = self._anchor_info(key, job_data, shot, index)
            if edit['kind'] == 'video' and anchor == 'previous' and index > 1 and any(
                j['shot'] == index - 1 and j['status'] in ACTIVE for j in state['jobs'].values()
            ):
                raise ApiError('前一镜头正在生成，请稍后再基于尾帧返工。', 409)
            previous = (state['approved'].get(str(index - 1)) if anchor == 'previous' and index > 1 else None)
            if previous and previous in state['jobs']:
                previous = state['jobs'][previous].get('pictureVersion')
            base = state['approved'].get(str(index))
            base_job = state['jobs'].get(base, {})
            job_id = uuid4().hex
            is_picture = edit['kind'] in ('video', 'patch')
            ai = self._has_comfy() and (edit['kind'] == 'video' or (edit['kind'] == 'patch' and edit.get('patchMode') == 'fl2v'))
            picture_version = job_id if is_picture else base_job.get('pictureVersion')
            comfy_spec = (self.comfy_pool.primary_url() if self.comfy_pool else self.comfy_url) if ai else None
            job = {
                **edit, 'id': job_id, 'shot': index, 'base': base, 'provider': comfy_spec,
                'number': 2 + sum(other['shot'] == index for other in state['jobs'].values()),
                'created': datetime.now(timezone.utc).isoformat(), 'seed': secrets.randbits(64),
                'anchorVersion': previous if edit['kind'] == 'video' else base_job.get('anchorVersion'),
                'pictureVersion': picture_version, 'attempt': 1, 'reused': False,
                'status': 'queued', 'progress': 0, 'message': '已加入队列。',
            }
            state['jobs'][job_id] = job
            self._save_state(gen_dir, state)
            self.active.add((key, job_id))
            try:
                self.worker.submit(self.process, key, job_id)
            except RuntimeError as error:
                self.active.discard((key, job_id))
                job['status'] = 'failed'
                job['message'] = '后台任务服务正在关闭。'
                self._save_state(gen_dir, state)
                raise ApiError(job['message'], 503) from error
            return self._public_job(key, job)

    def retry(self, key, index, job_id):
        if not isinstance(job_id, str):
            raise ApiError('版本 ID 无效。')
        with self.lock:
            gen_dir, _, state = self._load(key)
            job = state['jobs'].get(job_id)
            if not job or job['shot'] != index:
                raise ApiError('找不到该返工版本。', 404)
            if job['status'] != 'failed':
                raise ApiError('只有失败的任务可以继续。', 409)
            if any(other['shot'] == index and other['status'] in ACTIVE for other in state['jobs'].values()):
                raise ApiError('这个镜头已有任务在处理。', 409)
            job.update(status='queued', progress=0, message='正在继续原任务。')
            self._save_state(gen_dir, state)
            self.active.add((key, job_id))
            self.worker.submit(self.process, key, job_id)
            return self._public_job(key, job)

    def _update_job(self, key, job_id, **changes):
        with self.lock:
            gen_dir, _, state = self._load(key)
            if job_id in state['jobs']:
                state['jobs'][job_id].update(changes)
                self._save_state(gen_dir, state)

    def process(self, key, job_id):
        try:
            with self.lock:
                gen_dir, job_data, state = self._load(key)
                job = dict(state['jobs'][job_id])
            shot = job_data['shots'][job['shot'] - 1]
            sec = float(job.get('duration') or shot.get('duration') or self._clip_seconds(gen_dir, job_data))
            work_dir = gen_dir / 'rework' / job_id
            source = work_dir / 'source.mp4'
            output = work_dir / 'preview.mp4'
            work_dir.mkdir(parents=True, exist_ok=True)
            self._update_job(key, job_id, status='running', progress=12, message='正在准备镜头素材。')
            if not source.is_file():
                original = self._raw(gen_dir, state, job['shot'], job.get('base'))
                if job['kind'] == 'patch':
                    p_start, p_end = job['patchStart'], job['patchEnd']
                    if job.get('patchMode') == 'fl2v' and job['provider']:
                        bridge = work_dir / 'bridge.mp4'
                        self._generate_patch(key, original, job, bridge, p_start, p_end)
                        media.splice_video_patch(original, bridge, source, p_start, p_end, sec)
                    else:
                        media.repair_frames_blend(original, source, p_start, p_end, sec)
                elif job['provider']:
                    self._generate(key, gen_dir, job_data, state, shot, job, source, sec)
                else:
                    if job['kind'] == 'video':
                        render_local(original, source, [], False, zoom=True, duration=sec)
                    else:
                        pending = source.with_suffix('.part.mp4')
                        shutil.copyfile(original, pending)
                        pending.replace(source)
            self._update_job(key, job_id, progress=78, message='正在导出候选预览。')
            narration_file = None
            has_dialogue = bool((shot.get('dialogue') or '').strip())
            if not has_dialogue and job['audio'] == 'keep' and job['captions']:
                narration_text = ' '.join(cue['text'] for cue in job['captions'])
                narration_file = media.synthesize_narration(
                    narration_text, work_dir / 'narration.mp3', tone=shot.get('tone', '')
                )
            preview_captions = list(job.get('captions') or [])
            if not preview_captions and job['kind'] == 'video':
                line_text = (shot.get('dialogue') or shot.get('narration') or '').strip()
                if line_text:
                    style = 'Dialogue' if (shot.get('dialogue') or '').strip() else ('Inner' if shot.get('voiceType') == 'inner' else 'Narration')
                    win = media.detect_speech_window(
                        source, sec, h3_prompt=(job.get('h3Prompt') or shot.get('h3Prompt') or ''), dialogue=line_text,
                    ) if source.is_file() else None
                    c_start, c_end = (win[0], win[1]) if win else (0.15, max(1.2, sec - 0.15))
                    preview_captions = media.split_subtitle_cues(line_text, c_start, c_end, style=style)
            render_local(source, output, preview_captions, job['audio'] == 'mute', narration_file=narration_file, duration=sec)
            out_dur = sec
            try:
                out_dur = round(float(media.probe(output, 'format=duration').get('format', {}).get('duration') or sec), 2)
            except Exception:
                pass
            self._update_job(key, job_id, status='ready', progress=100, duration=out_dur, message='候选版本可预览。')
        except Exception as error:
            traceback.print_exc()
            self._update_job(key, job_id, status='failed', message=str(error)[:800] or '任务处理失败。')
        finally:
            self.active.discard((key, job_id))

    def _scene_ref_path(self, key, scene_id):
        if not scene_id:
            return None
        clean = re.sub(r'[^a-zA-Z0-9_-]+', '', str(scene_id))[:48]
        if not clean:
            return None
        folder = self.chapters.novel_directory(key[0]) / 'scenes'
        for ext in ('.png', '.jpg', '.jpeg', '.webp'):
            cand = folder / f'{clean}{ext}'
            if cand.is_file() and cand.stat().st_size > 1000:
                return cand
        return None

    def _run_comfy_idempotent(self, key, job, shot_index, wf_mode, prompt, first_frame, last_frame, dur, target, ref_audio=None, char_id='', extra_scene_ref=None):
        job_id = job['id']
        known_node = job.get('nodeUrl') or (self.comfy_pool.primary_url() if self.comfy_pool else job['provider']) or job['provider']
        template = json.loads((self.sample / 'workflow.json').read_text(encoding='utf-8'))
        roles = media.workflow_roles(template)
        quality = job.get('quality', 'fast')
        prompt_id = job.get('promptId')
        client_id = f'passage-rework-{job_id}-{job["attempt"]}'
        assets = [p for p in (first_frame, extra_scene_ref, last_frame, ref_audio) if p]
        fp = build_fingerprint(wf_mode, prompt, job['seed'], dur, quality, assets)
        if not prompt_id and self.ledger:
            action, rec = self.ledger.acquire(fp, client_id, job.get('idempotencyKey'))
            if action == 'reuse':
                pending = target.with_suffix('.part')
                shutil.copyfile(rec['artifact_path'], pending)
                pending.replace(target)
                self._update_job(key, job_id, reused=True, progress=65, message='命中算力幂等缓存，0 算力秒级复用。')
                return
            if action == 'active':
                prompt_id = rec.get('prompt_id') or media.recover_task(known_node, rec['client_id'])
                if prompt_id:
                    self._update_job(key, job_id, promptId=prompt_id, pendingSubmission=False, nodeUrl=known_node)
        if not prompt_id and job.get('pendingSubmission'):
            prompt_id = media.recover_task(known_node, client_id)
            if not prompt_id:
                if self.ledger:
                    self.ledger.mark_failed(fp)
                raise RuntimeError('云端暂未查到该提交，请核对原云机后再继续原任务。')
            self._update_job(key, job_id, promptId=prompt_id, pendingSubmission=False, nodeUrl=known_node)
        lease_ctx = nullcontext(known_node) if prompt_id else (
            self.comfy_pool.acquire() if self.comfy_pool and self.comfy_pool.enabled else nullcontext(known_node)
        )
        with lease_ctx as base:
            if not prompt_id:
                stat = media.request_json(base + '/system_stats', timeout=4)
                if not isinstance(stat, dict) or 'system' not in stat:
                    raise ValueError('该地址没有返回 ComfyUI 系统信息。')
                up_first = media.upload_frame(base, first_frame) if first_frame else None
                up_last = media.upload_frame(base, last_frame) if last_frame else None
                up_extra = []
                if extra_scene_ref and wf_mode == 'ref2v':
                    up_extra.append(
                        media.upload_file(base, extra_scene_ref, upload_name=f'scene_{extra_scene_ref.stem}{extra_scene_ref.suffix.lower()}')
                    )
                up_audio = (
                    media.upload_file(base, ref_audio, upload_name=f'{char_id or "char"}_voice{ref_audio.suffix.lower()}')
                    if (ref_audio and wf_mode == 'ref2v') else None
                )
                shot_label = f'第{key[1]}章第{key[2]}个片段第{shot_index:02d}镜头_返工'
                workflow = media.make_workflow(
                    template, roles, {'prompt': prompt, 'name': shot_label},
                    up_first, job_id, job['seed'], mode=wf_mode, duration=dur,
                    uploaded_last_image=up_last, quality=quality, uploaded_audio=up_audio,
                    extra_ref_images=up_extra or None,
                )
                self._update_job(key, job_id, pendingSubmission=True, nodeUrl=base)
                try:
                    result = media.request_json(base + '/prompt', {'prompt': workflow, 'client_id': client_id})
                except RuntimeError as error:
                    if isinstance(error.__cause__, media.HTTPError) and 400 <= error.__cause__.code < 500:
                        self._update_job(key, job_id, pendingSubmission=False)
                        if self.ledger:
                            self.ledger.mark_failed(fp)
                    raise
                prompt_id = result.get('prompt_id')
                if not prompt_id:
                    if self.ledger:
                        self.ledger.mark_failed(fp)
                    raise RuntimeError('云端未返回任务 ID，请继续原任务查询是否已提交。')
                self._update_job(key, job_id, promptId=prompt_id, pendingSubmission=False, nodeUrl=base)
                if self.ledger:
                    self.ledger.mark_submitted(fp, prompt_id)
            self._update_job(key, job_id, progress=35, message='云端排队或生成中。')
            try:
                item = media.wait_for_mp4(base, prompt_id, roles['save'], 900)
            except media.ComfyGenerationError:
                self._update_job(key, job_id, promptId=None, attempt=job['attempt'] + 1)
                if self.ledger:
                    self.ledger.mark_failed(fp)
                raise
            self._update_job(key, job_id, progress=65, message='正在下载云端结果。')
            media.download_mp4(base, item, target)
            if self.ledger:
                self.ledger.mark_ready(fp, target)

    def _generate_patch(self, key, original, job, bridge, start_sec, end_sec):
        work_dir = bridge.parent
        start_png = work_dir / f'patch_{job["id"]}_first.png'
        end_png = work_dir / f'patch_{job["id"]}_last.png'
        media.extract_frame_at(original, start_png, max(0.0, start_sec - 0.04))
        media.extract_frame_at(original, end_png, end_sec)
        dur = max(1.0, round(end_sec - start_sec, 2))
        prompt = (
            f'写实电影风，{dur:g}秒首尾帧过渡镜头。自然平滑承接首帧到尾帧的人物姿态与手部动作，'
            f'{job["prompt"]} 保持光影人物一致，画面无文字、标识和字幕。\n'
            f'overall_soundscape:\nQuiet ambient room tone, natural continuity.'
        )
        self._run_comfy_idempotent(key, job, job['shot'], 'fl2v', prompt, start_png, end_png, dur, bridge)

    def _generate(self, key, gen_dir, job_data, state, shot, job, source, sec=None):
        job_id, index = job['id'], job['shot']
        anchor, _ = self._anchor_info(key, job_data, shot, index)
        frame, wf_mode = None, 'i2v'
        char_id = shot.get('characterId') or ''
        char_info = (self.chapters.characters.get(key[0], char_id)
                     if char_id and self.chapters.characters else None)
        if anchor == 'previous':
            frame = source.parent / f'rework_{job_id}_start.png'
            if index > 1:
                media.extract_frame(self._raw(gen_dir, state, index - 1, job.get('anchorVersion')), frame, shot_seconds=sec)
            else:
                prev_key = job_data.get('previous')
                if prev_key:
                    prev_video = self.chapters.video_path(key[0], *prev_key)
                    media.extract_frame(prev_video, frame, shot_seconds=sec)
        elif anchor != 'cut' and self.chapters.characters:
            ref = self.chapters.characters.image_path(key[0], anchor)
            if ref and ref.is_file():
                frame = source.parent / f'rework_{job_id}_ref{ref.suffix}'
                shutil.copyfile(ref, frame)
                wf_mode = 'ref2v'
        ref_audio = None
        if wf_mode == 'ref2v' and char_id and self.chapters.characters and job['audio'] != 'mute' and (shot.get('dialogue') or '').strip():
            ref_audio = self.chapters.characters.voice_ref_path(key[0], char_id)
        scene_ref = self._scene_ref_path(key, shot.get('sceneId'))
        extra_scene_ref = scene_ref if (frame and wf_mode == 'ref2v' and scene_ref) else None
        if not frame and scene_ref:
            frame = scene_ref
            wf_mode = 'ref2v'
        shot_for_prompt = dict(shot)
        if job.get('h3Prompt'):
            shot_for_prompt['h3Prompt'] = job['h3Prompt']
        elif job['prompt'].strip() != (shot.get('prompt') or '').strip():
            shot_for_prompt.pop('h3Prompt', None)
        prompt = media.compose_h3_prompt(
            shot_for_prompt, job['prompt'], char_info, wf_mode=wf_mode, first_frame=frame,
            allow_audio=(job['audio'] != 'mute'), has_ref_audio=bool(ref_audio),
        )
        self._run_comfy_idempotent(
            key, job, index, wf_mode, prompt, frame, None, sec, source,
            ref_audio=ref_audio, char_id=char_id, extra_scene_ref=extra_scene_ref,
        )

    def approve(self, key, index, job_id, expected):
        with self.lock:
            gen_dir, job_data, state = self._load(key)
            if not 1 <= index <= len(job_data['shots']):
                raise ApiError('找不到这个镜头。', 404)
            current = state['approved'].get(str(index))
            if current != expected:
                raise ApiError('该镜头的采用版本刚刚已被更新，请刷新后再试。', 409)
            old_picture = state['jobs'][current].get('pictureVersion') if current else None
            if job_id is not None:
                job = state['jobs'].get(job_id)
                if not job or job['shot'] != index:
                    raise ApiError('找不到该返工版本。', 404)
                if job['status'] != 'ready':
                    raise ApiError('只能采用已就绪的候选版本。', 409)
                shot = job_data['shots'][index - 1]
                anchor, _ = self._anchor_info(key, job_data, shot, index)
                expected_anchor = (state['approved'].get(str(index - 1))
                                   if anchor == 'previous' and index > 1 else None)
                if expected_anchor and expected_anchor in state['jobs']:
                    expected_anchor = state['jobs'][expected_anchor].get('pictureVersion')
                if job['kind'] == 'video' and job.get('anchorVersion') != expected_anchor:
                    raise ApiError('前一镜头已切换采用版本，请重新生成此镜头。', 409)
            state['approved'][str(index)] = job_id
            state['stale'] = [item for item in state['stale'] if item != str(index)]
            new_picture = state['jobs'][job_id].get('pictureVersion') if job_id else None
            if new_picture != old_picture and index < len(job_data['shots']):
                next_shot = job_data['shots'][index]
                next_anchor, _ = self._anchor_info(key, job_data, next_shot, index + 1)
                if next_anchor == 'previous' and str(index + 1) not in state['stale']:
                    state['stale'].append(str(index + 1))
            self._republish(key, gen_dir, job_data, state)
            self._save_state(gen_dir, state)

    def _republish(self, key, gen_dir, job_data, state):
        sources, merged_shots = [], []
        for index, shot in enumerate(job_data['shots'], 1):
            ver = state['approved'].get(str(index))
            spec = dict(shot)
            if ver and ver in state['jobs']:
                approved_job = state['jobs'][ver]
                if approved_job['kind'] == 'post':
                    sources.append(gen_dir / 'rework' / ver / 'preview.mp4')
                    spec['postRendered'] = True
                else:
                    sources.append(gen_dir / 'rework' / ver / 'source.mp4')
                    text = ' '.join(c['text'] for c in approved_job.get('captions') or []).strip()
                    if text:
                        if (spec.get('dialogue') or '').strip():
                            spec['dialogue'] = text
                        else:
                            spec['narration'] = text
                    if approved_job.get('audio') == 'mute':
                        spec['muteAudio'] = True
            else:
                sources.append(gen_dir / f'shot-{index:02}.mp4')
            merged_shots.append(spec)
        exported = gen_dir / 'export.mp4'
        assemble_shots(
            sources, exported, shots=merged_shots,
            voice=job_data.get('voice'), inner_voice=job_data.get('innerVoice'),
            shot_seconds=self._clip_seconds(gen_dir, job_data),
        )
        final_target = self.chapters.video_path(*key)
        final_target.parent.mkdir(parents=True, exist_ok=True)
        pending = final_target.with_suffix('.part.mp4')
        shutil.copyfile(exported, pending)
        pending.replace(final_target)
        novel_id, chapter, _ = key
        maybe_assemble_chapter(self.chapters, novel_id, chapter)

    def media_path(self, url_path):
        match = PASSAGE_MEDIA_RE.fullmatch(url_path or '')
        if not match:
            return None
        novel_id, chapter, passage, rel = match.groups()
        gen_dir = self._gen_dir((novel_id, int(chapter), int(passage))).resolve()
        candidate = (gen_dir / rel).resolve()
        if not candidate.is_relative_to(gen_dir):
            return None
        if rel.startswith('posters/shot_') and not candidate.is_file():
            try:
                shot_num = int(rel[len('posters/shot_'):len('posters/shot_') + 3])
                if (gen_dir / f'shot-{shot_num:02}.mp4').is_file():
                    self._ensure_poster(gen_dir, shot_num)
            except Exception:
                return None
        return candidate if candidate.is_file() else None
