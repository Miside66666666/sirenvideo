"""Queue an approved passage, generate its shots in order, and publish the result."""
import json
import math
import shutil
import time
import traceback
from contextlib import nullcontext
from concurrent.futures import ThreadPoolExecutor
from threading import RLock
from uuid import uuid4

import media
from chapters import ChapterError
from idempotency import build_fingerprint

ACTIVE = ('queued', 'running')


def _encode_concat(inputs, filters, target):
    target.parent.mkdir(parents=True, exist_ok=True)
    partial = target.with_name(f'.{target.stem}-{uuid4().hex[:8]}.part.mp4')
    try:
        media.ffmpeg('-y', *inputs, '-filter_complex_threads', '2', '-filter_complex', ';'.join(filters),
                     '-map', '[v]', '-map', '[a]', '-threads', '2', '-c:v', 'libx264', '-preset', 'fast',
                     '-crf', '19', '-c:a', 'aac', '-movflags', '+faststart', partial.name, cwd=target.parent)
        partial.replace(target)
    finally:
        partial.unlink(missing_ok=True)


def _shot_duration(shot, fallback_seconds):
    raw = shot.get('duration') if isinstance(shot, dict) else None
    if isinstance(raw, (int, float)) and not isinstance(raw, bool) and raw > 0:
        return round(float(raw), 2)
    return float(fallback_seconds or media.SHOT_SECONDS)


def assemble_shots(sources, target, shots=None, voice=None, inner_voice=None, shot_seconds=None, trim_dead_air=True):
    inputs, filters, order = [], [], []
    narrations = []
    default_sec = float(shot_seconds or media.SHOT_SECONDS)
    narr_voice = media.NARRATOR_VOICES.get(voice, voice) if voice else media.NARRATOR_VOICES[media.DEFAULT_NARRATOR_VOICE]
    os_voice = media.NARRATOR_VOICES.get(inner_voice, inner_voice) if inner_voice else media.NARRATOR_VOICES[media.DEFAULT_INNER_VOICE]
    shot_eff_durs = []
    for index, source in enumerate(sources):
        inputs.extend(('-i', str(source.resolve())))
        metadata = media.probe(source, 'stream=codec_type,width,height')
        if index == 0:
            first = next(stream for stream in metadata['streams'] if stream['codec_type'] == 'video')
            width, height = first['width'] // 2 * 2, first['height'] // 2 * 2
        has_audio = any(stream['codec_type'] == 'audio' for stream in metadata['streams'])
        audio = (f'[{index}:a:0]aformat=sample_rates=48000:channel_layouts=stereo,apad'
                 if has_audio else 'anullsrc=r=48000:cl=stereo')
        shot = shots[index] if shots and index < len(shots) else {}
        cap_sec = _shot_duration(shot, default_sec)
        dialogue = (shot.get('dialogue') or '').strip()
        narration = '' if dialogue else (shot.get('narration') or '').strip()
        vtype = 'dialogue' if dialogue else ('inner' if shot.get('voiceType') == 'inner' else 'narration')
        tone = (shot.get('tone') or '').strip()
        eff_sec = cap_sec

        if shot.get('postRendered'):
            filters.append(f'{audio},atrim=duration={eff_sec:.2f},asetpts=PTS-STARTPTS[a{index}]')
        elif shot.get('muteAudio'):
            filters.append(f'anullsrc=r=48000:cl=stereo,atrim=duration={eff_sec:.2f},asetpts=PTS-STARTPTS[a{index}]')
        elif narration:
            is_inner = (vtype == 'inner')
            tts_file = media.synthesize_narration(
                narration,
                target.parent / f'{"inner" if is_inner else "narration"}_{index + 1:02}.mp3',
                tone=tone,
                voice=os_voice if is_inner else narr_voice,
                inner=is_inner,
            )
            if tts_file:
                tts_dur = float(media.probe(tts_file, 'format=duration').get('format', {}).get('duration', 0) or 0)
                if trim_dead_air and tts_dur > 0.2:
                    # Cut dead air tightly after narration/OS finishes (keep 0.35s breath pause, min 2.2s).
                    eff_sec = round(min(cap_sec, max(2.2, tts_dur + 0.50)), 2)
                narrations.append((index, tts_file, tts_dur, eff_sec, is_inner))
            else:
                filters.append(f'{audio},volume=0.15,atrim=duration={eff_sec:.2f},asetpts=PTS-STARTPTS[a{index}]')
        elif dialogue:
            if trim_dead_air and has_audio:
                eff_sec = media.detect_speech_end(source, max_duration=cap_sec, min_duration=2.4, tail_pad=0.45)
            filters.append(f'{audio},afade=t=in:st=0:d=0.20,atrim=duration={eff_sec:.2f},asetpts=PTS-STARTPTS[a{index}]')
        else:
            filters.append(f'{audio},volume=0.15,atrim=duration={eff_sec:.2f},asetpts=PTS-STARTPTS[a{index}]')

        shot_eff_durs.append(eff_sec)
        filters.append(
            f'[{index}:v:0]fps=24,scale={width}:{height}:force_original_aspect_ratio=decrease:force_divisible_by=2,'
            f'pad={width}:{height}:(ow-iw)/2:(oh-ih)/2,setsar=1,format=yuv420p,'
            f'tpad=stop_mode=clone:stop_duration={eff_sec:.2f},trim=duration={eff_sec:.2f},setpts=PTS-STARTPTS[v{index}]'
        )
        order.append(f'[v{index}][a{index}]')

    for tts_order_i, (index, tts_file, tts_dur, eff_sec, is_inner) in enumerate(narrations):
        tts_idx = len(sources) + tts_order_i
        inputs.extend(('-i', str(tts_file.resolve())))
        max_tts = max(1.0, eff_sec - 0.35)
        tempo = f'atempo={min(1.8, tts_dur / max_tts):.3f},' if tts_dur > max_tts + 0.05 else ''
        # Subtle short-drama inner-monologue reverb distinguishes protagonist OS from narrator.
        os_fx = 'highpass=f=120,aecho=0.8:0.7:45:0.22,' if is_inner else ''
        filters.append(
            f'[{tts_idx}:a:0]aformat=sample_rates=48000:channel_layouts=stereo,{tempo}{os_fx}'
            f'adelay=120|120,apad,atrim=duration={eff_sec:.2f},asetpts=PTS-STARTPTS[a{index}]'
        )
    cues = []
    if shots:
        cursor = 0.0
        for index, shot in enumerate(shots):
            eff_sec = shot_eff_durs[index] if index < len(shot_eff_durs) else default_sec
            if not shot.get('postRendered'):
                dialogue = (shot.get('dialogue') or '').strip()
                narration = '' if dialogue else (shot.get('narration') or '').strip()
                text = dialogue or narration
                if text:
                    if dialogue:
                        style, disp = 'Dialogue', text
                    elif shot.get('voiceType') == 'inner':
                        style = 'Inner'
                        disp = text if text.startswith(('（', '(')) else f'（内心）{text}'
                    else:
                        style, disp = 'Narration', text
                    cues.append({
                        'start': round(cursor + 0.12, 2),
                        'end': round(cursor + max(0.4, eff_sec - 0.12), 2),
                        'text': disp,
                        'style': style,
                    })
            cursor += eff_sec
    if cues:
        media.write_ass(target.parent / 'subtitle.ass', cues, width, height)
        filters.append(''.join(order) + f'concat=n={len(sources)}:v=1:a=1[v_raw][a];[v_raw]ass=subtitle.ass[v]')
    else:
        filters.append(''.join(order) + f'concat=n={len(sources)}:v=1:a=1[v][a]')
    _encode_concat(inputs, filters, target)


def assemble_chapter(sources, target):
    """Concatenate all passage videos of a chapter into one seamless MP4."""
    inputs, filters, order = [], [], []
    for index, source in enumerate(sources):
        inputs.extend(('-i', str(source.resolve())))
        metadata = media.probe(source, 'stream=codec_type,width,height')
        if index == 0:
            first = next(stream for stream in metadata['streams'] if stream['codec_type'] == 'video')
            width, height = first['width'] // 2 * 2, first['height'] // 2 * 2
        filters.append(
            f'[{index}:v:0]fps=24,scale={width}:{height}:force_original_aspect_ratio=decrease:force_divisible_by=2,'
            f'pad={width}:{height}:(ow-iw)/2:(oh-ih)/2,setsar=1,format=yuv420p,setpts=PTS-STARTPTS[v{index}]'
        )
        has_audio = any(stream['codec_type'] == 'audio' for stream in metadata['streams'])
        audio = (f'[{index}:a:0]aformat=sample_rates=48000:channel_layouts=stereo'
                 if has_audio else 'anullsrc=r=48000:cl=stereo')
        filters.append(f'{audio},asetpts=PTS-STARTPTS[a{index}]')
        order.append(f'[v{index}][a{index}]')
    filters.append(''.join(order) + f'concat=n={len(sources)}:v=1:a=1[v][a]')
    _encode_concat(inputs, filters, target)


_CHAPTER_LOCK_GUARD = RLock()
_CHAPTER_LOCKS = {}


def maybe_assemble_chapter(chapters, novel_id, number):
    """Automatically merge chapter.mp4 when every passage video in a chapter is complete."""
    with _CHAPTER_LOCK_GUARD:
        lock = _CHAPTER_LOCKS.setdefault((novel_id, int(number)), RLock())
    with lock:
        detail = chapters.detail(novel_id, int(number))
        if not detail or not detail['passageCount'] or detail['completedCount'] < detail['passageCount']:
            return False
        sources = [chapters.video_path(novel_id, int(number), i) for i in range(1, detail['passageCount'] + 1)]
        if not all(src.is_file() for src in sources):
            return False
        assemble_chapter(sources, chapters.chapter_video_path(novel_id, int(number)))
        return True


class PassageJobs:
    def __init__(self, chapters, worker, sample, comfy_url, ledger=None, comfy_pool=None):
        self.chapters = chapters
        self.worker = worker
        self.sample = sample
        self.comfy_url = comfy_url
        self.comfy_pool = comfy_pool
        self.ledger = ledger
        self.lock = RLock()
        self.active = set()

    def _can_generate(self):
        return bool(self.comfy_pool.enabled) if self.comfy_pool else bool(self.comfy_url)

    def _cluster_spec(self):
        if self.comfy_pool and self.comfy_pool.enabled:
            return self.comfy_pool.raw_spec
        return self.comfy_url

    def _node_lease(self):
        if self.comfy_pool and self.comfy_pool.enabled:
            return self.comfy_pool.acquire()
        return nullcontext(self.comfy_url)

    def directory(self, key):
        novel_id, chapter, passage = key
        return self.chapters.video_directory(novel_id, chapter) / '.generation' / str(passage)

    def read(self, key):
        path = self.directory(key) / 'job.json'
        return json.loads(path.read_text(encoding='utf-8')) if path.is_file() else None

    def save(self, key, job):
        directory = self.directory(key)
        directory.mkdir(parents=True, exist_ok=True)
        pending = directory / 'job.tmp'
        pending.write_text(json.dumps(job, ensure_ascii=False), encoding='utf-8')
        pending.replace(directory / 'job.json')

    def status(self, key):
        with self.lock:
            job = self.read(key)
            if job and job['status'] in ACTIVE and key not in self.active:
                job.update(status='failed', message='服务已重启。可继续这个任务，已生成的镜头会复用。')
                self.save(key, job)
            if job is None:
                return {'status': 'idle', 'canGenerate': self._can_generate()}
            final = self.chapters.video_path(*key)
            return {field: job[field] for field in ('status', 'completed', 'message')} | {
                'total': len(job['shots']), 'canGenerate': self._can_generate(),
                'videoUrl': self.chapters.video_url(*key) if final.is_file() else None,
            }

    def schedule(self, key, retry=False, voice=None, inner_voice=None):
        if not self._can_generate():
            raise ChapterError('请配置 ComfyUI 地址后再生成成片。')
        if self.chapters.video_path(*key).is_file():
            raise ChapterError('这个片段已经有成片。')
        with self.lock:
            if key in self.active:
                return self.status(key)
            self.status(key)
            job = self.read(key)
            spec = self._cluster_spec()
            if retry:
                if not job or job['status'] != 'failed':
                    raise ChapterError('只有失败的任务可以继续。')
            else:
                if job and job['status'] == 'failed':
                    raise ChapterError('请点「继续生成」来复用此片段已生成的镜头。')
                draft = self.chapters.draft(*key, 'get')
                if not draft or not draft['reviewed'] or not draft['shots']:
                    raise ChapterError('请先保存并审核分镜。')
                previous = None
                if draft['shots'][0]['transition'] == 'continue':
                    previous = self.chapters.previous_passage(*key)
                    if not previous or not self.chapters.video_path(key[0], *previous).is_file():
                        raise ChapterError('上一片段还没有成片，请先完成上一片段，或将第一镜改为独立起镜。')
                job = {'id': uuid4().hex, 'shots': draft['shots'], 'previous': previous,
                       'shotSeconds': media.SHOT_SECONDS,
                       'voice': voice or media.DEFAULT_NARRATOR_VOICE,
                       'innerVoice': inner_voice or media.DEFAULT_INNER_VOICE,
                       'cloud': {}, 'completed': 0, 'comfyUrl': spec}
            if voice:
                job['voice'] = voice
            if inner_voice:
                job['innerVoice'] = inner_voice
            if job.get('comfyUrl') != spec:
                job['comfyUrl'] = spec
            job.update(status='queued', message='正在排队。')
            self.save(key, job)
            self.active.add(key)
            try:
                self.worker.submit(self.process, key, job)
            except RuntimeError as error:
                self.active.discard(key)
                job.update(status='failed', message='后台任务服务正在关闭，请重启后继续。')
                self.save(key, job)
                raise ChapterError(job['message']) from error
            return self.status(key)

    def update(self, key, job, **values):
        with self.lock:
            job.update(values)
            self.save(key, job)

    def _run_shot_chain(self, key, job, folder, template, roles, chain):
        total = len(job['shots'])
        for index in chain:
            shot = job['shots'][index - 1]
            source = folder / f'shot-{index:02}.mp4'
            frame_info = self.first_frame(key, job, folder, index) if not source.is_file() else (None, 'i2v')
            first, wf_mode = frame_info if isinstance(frame_info, tuple) else (frame_info, 'i2v')
            self.update(key, job, status='running', message=f'正在处理镜头 {index}/{total}。')
            if not source.is_file():
                self.render_shot(key, job, shot, template, roles, first, source, index, wf_mode=wf_mode)
            char_id = shot.get('characterId')
            if char_id:
                self._maybe_cache_character_anchor(key, char_id, source)
            tail = folder / f'shot-{index:02}-last.png'
            if not tail.is_file():
                media.extract_frame(source, tail, shot_seconds=_shot_duration(shot, job.get('shotSeconds', media.SHOT_SECONDS)))
            done = sum(1 for i in range(1, total + 1) if (folder / f'shot-{i:02}.mp4').is_file())
            self.update(key, job, completed=max(job['completed'], done))

    def _dependency_chains(self, key, job):
        chains = []
        for index, shot in enumerate(job['shots'], 1):
            depends = shot.get('transition') == 'continue' and index > 1
            if depends:
                prev_char = self._previous_shot_character(key, job, index)
                if prev_char is not None and prev_char != shot.get('characterId', ''):
                    depends = False
            if depends and chains:
                chains[-1].append(index)
            else:
                chains.append([index])
        return chains

    def process(self, key, job):
        folder = self.directory(key)
        state, message = 'failed', '生成任务已中断，请继续原任务。'
        try:
            if not self.chapters.video_path(*key).is_file():
                template = json.loads((self.sample / 'workflow.json').read_text(encoding='utf-8'))
                roles = media.workflow_roles(template)
                chains = self._dependency_chains(key, job)
                pool_workers = self.comfy_pool.max_workers() if self.comfy_pool else 1
                if pool_workers > 1 and len(chains) > 1:
                    with ThreadPoolExecutor(max_workers=min(pool_workers, len(chains))) as pool_exec:
                        futures = [
                            pool_exec.submit(self._run_shot_chain, key, job, folder, template, roles, chain)
                            for chain in chains
                        ]
                        for fut in futures:
                            fut.result()
                else:
                    for chain in chains:
                        self._run_shot_chain(key, job, folder, template, roles, chain)
                sources = [folder / f'shot-{i:02}.mp4' for i in range(1, len(job['shots']) + 1)]
                self.update(key, job, message='正在合并镜头。')
                exported = folder / 'export.mp4'
                if not exported.is_file():
                    assemble_shots(sources, exported, shots=job['shots'],
                                   voice=job.get('voice'), inner_voice=job.get('innerVoice'),
                                   shot_seconds=job.get('shotSeconds', media.SHOT_SECONDS))
                with exported.open('rb') as stream:
                    try:
                        self.chapters.save_video(*key, exported.stat().st_size, stream)
                    except ChapterError:
                        if not self.chapters.video_path(*key).is_file():
                            raise
            merged = maybe_assemble_chapter(self.chapters, key[0], key[1])
            state, message = 'ready', ('片段成片已完成，整章完整视频已自动合成。' if merged else '成片已完成。')
        except Exception as error:
            traceback.print_exc()
            description = str(error)[:450] if isinstance(error, (ValueError, RuntimeError, ChapterError)) else ''
            state, message = 'failed', description or '视频处理失败，请检查后端日志。'
        finally:
            with self.lock:
                self.active.discard(key)
                self.update(key, job, status=state, message=message)

    def _char_anchor_path(self, key, char_id):
        return self.chapters.video_directory(key[0], key[1]) / '.char_anchors' / f'{char_id}.png'

    def _maybe_cache_character_anchor(self, key, char_id, source):
        if self.chapters.characters:
            ref = self.chapters.characters.image_path(key[0], char_id)
            if ref and ref.is_file():
                return
        with self.lock:
            anchor = self._char_anchor_path(key, char_id)
            if not anchor.is_file():
                anchor.parent.mkdir(parents=True, exist_ok=True)
                try:
                    media.extract_frame(source, anchor, reference=True)
                except Exception:
                    anchor.unlink(missing_ok=True)

    def _previous_shot_character(self, key, job, index):
        if index > 1:
            return job['shots'][index - 2].get('characterId', '')
        prev_key = job.get('previous')
        if not prev_key:
            return None
        prior_job = self.read((key[0], *prev_key))
        if prior_job and prior_job.get('shots'):
            return prior_job['shots'][-1].get('characterId', '')
        return None

    def first_frame(self, key, job, folder, index):
        shot = job['shots'][index - 1]
        can_continue = shot['transition'] == 'continue'
        if can_continue:
            prev_char = self._previous_shot_character(key, job, index)
            if prev_char is not None and prev_char != shot.get('characterId', ''):
                can_continue = False
        if not can_continue:
            char_id = shot.get('characterId')
            if char_id:
                ref = self.chapters.characters.image_path(key[0], char_id) if self.chapters.characters else None
                if not (ref and ref.is_file()):
                    cached = self._char_anchor_path(key, char_id)
                    ref = cached if cached.is_file() else None
                if ref and ref.is_file():
                    first = folder / f'{job["id"]}-shot-{index:02}-ref{ref.suffix}'
                    if not first.is_file():
                        pending = first.with_suffix('.part' + ref.suffix)
                        shutil.copyfile(ref, pending)
                        pending.replace(first)
                    # Cut shots with a character portrait use MiniMaxH3ReferenceToVideo (ref2v) instead of I2V first_frame.
                    return first, 'ref2v'
            return None, 'i2v'
        first = folder / f'{job["id"]}-shot-{index:02}-first.png'
        if first.is_file():
            return first, 'i2v'
        if index == 1:
            previous = self.chapters.video_path(key[0], *job['previous'])
            metadata = media.probe(previous, 'format=duration:stream=codec_type,duration')
            video = next(item for item in metadata['streams'] if item['codec_type'] == 'video')
            try:
                length = float(video['duration'])
            except (KeyError, ValueError):
                length = float(metadata['format']['duration'])
            start = max(0, length - 0.1) if math.isfinite(length) else 0
            pending = first.with_suffix('.part.png')
            media.ffmpeg('-y', '-ss', f'{start:.3f}', '-i', str(previous), '-map', '0:v:0',
                         '-frames:v', '1', '-update', '1', str(pending))
            pending.replace(first)
        else:
            pending = first.with_suffix('.part.png')
            shutil.copyfile(folder / f'shot-{index-1:02}-last.png', pending)
            pending.replace(first)
        return first, 'i2v'

    def render_shot(self, key, job, shot, template, roles, first, target, index, wf_mode='i2v'):
        with self.lock:
            cloud = dict(job['cloud'].setdefault(str(index), {'attempt': 1}))
            job['cloud'][str(index)] = cloud
        client_id = f'passage-{job["id"]}-{index}-{cloud["attempt"]}'
        prompt_id = cloud.get('promptId')
        char_info = None
        char_id = shot.get('characterId')
        if char_id and self.chapters.characters:
            char_info = self.chapters.characters.get(key[0], char_id)
        prompt = media.compose_h3_prompt(shot, shot['prompt'], char_info, wf_mode=wf_mode, first_frame=first)
        seed_val = int(job['id'][:16], 16) + index + cloud['attempt']
        dur = _shot_duration(shot, job.get('shotSeconds', media.SHOT_SECONDS))
        fp = build_fingerprint(wf_mode, prompt, seed_val, dur, 'fast', [first] if first else ())
        known_node = cloud.get('nodeUrl') or (self.comfy_pool.primary_url() if self.comfy_pool else self.comfy_url)
        if not prompt_id and self.ledger:
            action, rec = self.ledger.acquire(fp, client_id)
            if action == 'reuse':
                pending = target.with_suffix('.part')
                shutil.copyfile(rec['artifact_path'], pending)
                pending.replace(target)
                return
            if action == 'active':
                prompt_id = rec.get('prompt_id') or media.recover_task(known_node, rec['client_id'])
                if prompt_id:
                    with self.lock:
                        job['cloud'][str(index)].update(promptId=prompt_id, pending=False, nodeUrl=known_node)
                        self.save(key, job)
        if not prompt_id and cloud.get('pending'):
            prompt_id = media.recover_task(known_node, client_id)
            if not prompt_id:
                if self.ledger:
                    self.ledger.mark_failed(fp)
                raise ChapterError('此镜头的云端提交还未确认，请检查原 ComfyUI 队列后再继续。')
            with self.lock:
                job['cloud'][str(index)].update(promptId=prompt_id, pending=False, nodeUrl=known_node)
                self.save(key, job)

        lease_ctx = nullcontext(known_node) if prompt_id else self._node_lease()
        with lease_ctx as base:
            if not prompt_id:
                uploaded = media.upload_frame(base, first) if first else None
                shot_label = f'第{key[1]}章第{key[2]}个片段第{index:02d}镜头'
                workflow = media.make_workflow(template, roles, {'prompt': prompt, 'name': shot_label},
                                               uploaded, job['id'], seed_val, mode=wf_mode, duration=dur)
                with self.lock:
                    job['cloud'][str(index)].update(pending=True, nodeUrl=base)
                    self.save(key, job)
                try:
                    result = media.request_json(base + '/prompt', {'prompt': workflow, 'client_id': client_id})
                except RuntimeError as error:
                    cause = error.__cause__
                    if isinstance(cause, media.HTTPError) and 400 <= cause.code < 500 and cause.code != 408:
                        with self.lock:
                            job['cloud'][str(index)]['pending'] = False
                            self.save(key, job)
                        if self.ledger:
                            self.ledger.mark_failed(fp)
                    raise
                prompt_id = result.get('prompt_id')
                if not prompt_id:
                    if self.ledger:
                        self.ledger.mark_failed(fp)
                    raise ChapterError('ComfyUI 未返回任务编号，请检查其队列后再继续。')
                with self.lock:
                    job['cloud'][str(index)].update(promptId=prompt_id, pending=False, nodeUrl=base)
                    self.save(key, job)
                if self.ledger:
                    self.ledger.mark_submitted(fp, prompt_id)
            try:
                item = media.wait_for_mp4(base, prompt_id, roles['save'], 900)
            except media.ComfyGenerationError:
                with self.lock:
                    cur = job['cloud'][str(index)]
                    cur.update(promptId=None, attempt=cur['attempt'] + 1)
                    self.save(key, job)
                if self.ledger:
                    self.ledger.mark_failed(fp)
                raise
            media.download_mp4(base, item, target)
            if self.ledger:
                self.ledger.mark_ready(fp, target)


class ChapterAutomator:
    """Sequential end-to-end automation: draft -> approve -> render -> auto-merge chapter.mp4."""

    def __init__(self, chapters, passage_jobs):
        self.chapters = chapters
        self.passage_jobs = passage_jobs
        self.executor = ThreadPoolExecutor(max_workers=4)
        self.lock = RLock()
        self.jobs = {}

    def status(self, novel_id, chapter):
        key = (novel_id, int(chapter))
        with self.lock:
            state = dict(self.jobs.get(key) or {'status': 'idle', 'message': ''})
        detail = self.chapters.detail(novel_id, int(chapter))
        if detail:
            state.setdefault('totalPassages', detail['passageCount'])
            state['completedPassages'] = detail['completedCount']
            state['chapterVideoUrl'] = detail['chapterVideoUrl']
        return state

    def start(self, novel_id, chapter, voice=None, inner_voice=None):
        detail = self.chapters.detail(novel_id, int(chapter))
        if detail is None or not detail['passageCount']:
            raise ChapterError('找不到该章节或正文为空。')
        if not self.passage_jobs._can_generate():
            raise ChapterError('请配置 ComfyUI 地址后再启动整章自动生成。')
        key = (novel_id, int(chapter))
        with self.lock:
            existing = self.jobs.get(key)
            if existing and existing['status'] == 'running':
                return self.status(novel_id, chapter)
            self.jobs[key] = {
                'status': 'running',
                'currentPassage': 1,
                'totalPassages': detail['passageCount'],
                'completedPassages': detail['completedCount'],
                'message': '正在初始化整章全自动流水线…',
                'error': None,
            }
            self.executor.submit(self._run, novel_id, int(chapter), voice, inner_voice)
        return self.status(novel_id, chapter)

    def _update(self, key, **fields):
        with self.lock:
            self.jobs[key].update(fields)

    def _run(self, novel_id, chapter, voice=None, inner_voice=None):
        key = (novel_id, chapter)
        try:
            detail = self.chapters.detail(novel_id, chapter)
            total = detail['passageCount']
            for idx in range(1, total + 1):
                p_key = (novel_id, chapter, idx)
                if self.chapters.video_path(*p_key).is_file():
                    continue
                self._update(key, currentPassage=idx, message=f'第 {idx}/{total} 段：生成并审核分镜中…')
                draft = self.chapters.draft(*p_key, 'get')
                if not draft or not draft.get('shots'):
                    draft = self.chapters.draft(*p_key, 'generate')
                if not draft.get('reviewed'):
                    draft = self.chapters.draft(*p_key, 'review', edits=draft['shots'])
                self._update(key, currentPassage=idx, message=f'第 {idx}/{total} 段：正在提交并渲染视频…')
                existing_status = self.passage_jobs.status(p_key)
                if existing_status['status'] not in ACTIVE:
                    self.passage_jobs.schedule(
                        p_key, retry=(existing_status['status'] == 'failed'),
                        voice=voice, inner_voice=inner_voice,
                    )
                while True:
                    st = self.passage_jobs.status(p_key)
                    if st['status'] == 'ready' or self.chapters.video_path(*p_key).is_file():
                        break
                    if st['status'] == 'failed':
                        raise ChapterError(f'第 {idx} 段生成失败：{st.get("message") or "未知错误"}')
                    self._update(
                        key,
                        currentPassage=idx,
                        message=f'第 {idx}/{total} 段：{st.get("message") or "生成中"}（{st.get("completed", 0)}/{st.get("total", len(draft["shots"]))} 镜）',
                    )
                    time.sleep(2.5)
            self._update(key, message='全部片段已完成，正在确认整章自动合片…')
            maybe_assemble_chapter(self.chapters, novel_id, chapter)
            self._update(key, status='ready', currentPassage=total, message='整章全自动生成与合片已完成。')
        except Exception as error:
            traceback.print_exc()
            self._update(key, status='failed', error=str(error)[:450], message=str(error)[:450] or '整章自动流程失败。')