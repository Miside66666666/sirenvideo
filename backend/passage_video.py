"""Queue an approved passage, generate its shots in order, and publish the result."""
import json
import math
import os
import re
import shutil
import time
import traceback
from contextlib import nullcontext
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone
from threading import RLock
from uuid import uuid4

import critic_qa
import fonts
import keyframe
import mastering
import media
import storage
from chapters import ChapterError
from idempotency import build_fingerprint
from pipeline_scheduler import HitlBlockedSignal, Lane, PipelineScheduler, Task

ACTIVE = ('queued', 'running')


def _scheduler_enabled():
    return os.environ.get('SCHEDULER_ENABLED', '1') != '0'


def _encode_concat(inputs, filters, target):
    target.parent.mkdir(parents=True, exist_ok=True)
    partial = target.with_name(f'.{target.stem}-{uuid4().hex[:8]}.part.mp4')
    try:
        media.ffmpeg('-y', *inputs, '-filter_complex_threads', '2', '-filter_complex', ';'.join(filters),
                     '-map', '[v]', '-map', '[a]', *media.video_encoder_args('final', threads=2),
                     '-c:a', 'aac', '-movflags', '+faststart', partial.name, cwd=target.parent)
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
    shot_sub_windows = []
    for index, source in enumerate(sources):
        inputs.extend(('-i', str(source.resolve())))
        metadata = media.probe(source, 'stream=codec_type,width,height:format=duration')
        if index == 0:
            first = next(stream for stream in metadata['streams'] if stream['codec_type'] == 'video')
            width, height = first['width'] // 2 * 2, first['height'] // 2 * 2
        has_audio = any(stream['codec_type'] == 'audio' for stream in metadata['streams'])
        raw_dur = float(metadata.get('format', {}).get('duration', 0) or 0)
        audio = (f'[{index}:a:0]aformat=sample_rates=48000:channel_layouts=stereo,apad'
                 if has_audio else 'anullsrc=r=48000:cl=stereo')
        shot = shots[index] if shots and index < len(shots) else {}
        cap_sec = _shot_duration(shot, default_sec)
        # Never truncate MiniMax H3's aligned 17k+5 frame tail (e.g. 6.58s vs 6.00s) mid-word.
        max_clip_sec = round(max(cap_sec, raw_dur), 2) if raw_dur > 0.2 else cap_sec
        dialogue = (shot.get('dialogue') or '').strip()
        narration = '' if dialogue else (shot.get('narration') or '').strip()
        vtype = 'dialogue' if dialogue else ('inner' if shot.get('voiceType') == 'inner' else 'narration')
        tone = (shot.get('tone') or '').strip()
        h3_prompt = (shot.get('h3Prompt') or '').strip()
        shot2_ts = media.parse_shot2_timestamp(h3_prompt)
        native_inner = (
            vtype == 'inner'
            and has_audio
            and bool(shot.get('nativeInnerAudio'))
        )
        eff_sec = cap_sec
        sub_win = None

        if shot.get('postRendered'):
            eff_sec = max_clip_sec if raw_dur > 0.2 else cap_sec
            filters.append(f'{audio},atrim=duration={eff_sec:.2f},asetpts=PTS-STARTPTS[a{index}]')
        elif shot.get('muteAudio'):
            filters.append(f'anullsrc=r=48000:cl=stereo,atrim=duration={eff_sec:.2f},asetpts=PTS-STARTPTS[a{index}]')
        elif native_inner:
            # Keep H3's native same-character-timbre off-screen voiceover with subtle inner-monologue reverb!
            if trim_dead_air:
                min_in = (shot2_ts + 1.40) if (shot2_ts and shot2_ts < max_clip_sec - 0.5) else 2.4
                eff_sec = media.detect_speech_end(source, max_duration=max_clip_sec, min_duration=min(max_clip_sec, min_in), tail_pad=0.45)
            else:
                eff_sec = max_clip_sec
            sub_win = media.detect_speech_window(source, eff_sec, h3_prompt=h3_prompt, dialogue=narration)
            fade_out_st = max(0.0, eff_sec - 0.12)
            filters.append(
                f'{audio},highpass=f=120,aecho=0.8:0.7:42:0.16,afade=t=in:st=0:d=0.10,atrim=duration={eff_sec:.2f},'
                f'afade=t=out:st={fade_out_st:.2f}:d=0.12,asetpts=PTS-STARTPTS[a{index}]'
            )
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
                    # Preserve full [Shot 2] visual payoff (~1.4s after cut) so multi-shot clips never flash-cut mid-beat.
                    visual_floor = (shot2_ts + 1.45) if (shot2_ts and shot2_ts < max_clip_sec - 0.5) else 2.2
                    eff_sec = round(min(max_clip_sec, max(visual_floor, tts_dur + 0.42)), 2)
                sub_win = (0.10, round(min(eff_sec - 0.08, 0.10 + tts_dur), 2))
                narrations.append((index, tts_file, tts_dur, eff_sec, is_inner))
            else:
                filters.append(f'{audio},volume=0.15,atrim=duration={eff_sec:.2f},asetpts=PTS-STARTPTS[a{index}]')
        elif dialogue:
            if trim_dead_air and has_audio:
                min_dlg = (shot2_ts + 1.40) if (shot2_ts and shot2_ts < max_clip_sec - 0.5) else 2.4
                eff_sec = media.detect_speech_end(source, max_duration=max_clip_sec, min_duration=min(max_clip_sec, min_dlg), tail_pad=0.45)
            else:
                eff_sec = max_clip_sec
            sub_win = media.detect_speech_window(source, eff_sec, h3_prompt=h3_prompt, dialogue=dialogue)
            fade_out_st = max(0.0, eff_sec - 0.12)
            filters.append(
                f'{audio},afade=t=in:st=0:d=0.10,atrim=duration={eff_sec:.2f},'
                f'afade=t=out:st={fade_out_st:.2f}:d=0.12,asetpts=PTS-STARTPTS[a{index}]'
            )
        else:
            filters.append(f'{audio},volume=0.15,atrim=duration={eff_sec:.2f},asetpts=PTS-STARTPTS[a{index}]')

        shot_eff_durs.append(eff_sec)
        shot_sub_windows.append(sub_win or (0.10, max(0.45, eff_sec - 0.10)))
        filters.append(
            f'[{index}:v:0]fps=24,scale={width}:{height}:force_original_aspect_ratio=decrease:force_divisible_by=2,'
            f'pad={width}:{height}:(ow-iw)/2:(oh-ih)/2,setsar=1,format=yuv420p,'
            f'tpad=stop_mode=clone:stop_duration={eff_sec:.2f},trim=duration={eff_sec:.2f},setpts=PTS-STARTPTS[v{index}]'
        )
        order.append(f'[v{index}][a{index}]')

    for tts_order_i, (index, tts_file, tts_dur, eff_sec, is_inner) in enumerate(narrations):
        tts_idx = len(sources) + tts_order_i
        inputs.extend(('-i', str(tts_file.resolve())))
        max_tts = max(1.0, eff_sec - 0.30)
        tempo = f'atempo={min(1.8, tts_dur / max_tts):.3f},' if tts_dur > max_tts + 0.05 else ''
        # Subtle short-drama inner-monologue reverb distinguishes protagonist OS from narrator.
        os_fx = 'highpass=f=120,aecho=0.8:0.7:45:0.22,' if is_inner else ''
        fade_out_st = max(0.0, eff_sec - 0.12)
        filters.append(
            f'[{tts_idx}:a:0]aformat=sample_rates=48000:channel_layouts=stereo,{tempo}{os_fx}'
            f'adelay=100|100,apad,atrim=duration={eff_sec:.2f},'
            f'afade=t=out:st={fade_out_st:.2f}:d=0.12,asetpts=PTS-STARTPTS[a{index}]'
        )
    cues = []
    if shots:
        cursor = 0.0
        for index, shot in enumerate(shots):
            eff_sec = shot_eff_durs[index] if index < len(shot_eff_durs) else default_sec
            win_s, win_e = shot_sub_windows[index] if index < len(shot_sub_windows) else (0.10, max(0.45, eff_sec - 0.10))
            if not shot.get('postRendered'):
                dialogue = (shot.get('dialogue') or '').strip()
                narration = '' if dialogue else (shot.get('narration') or '').strip()
                text = dialogue or narration
                if text:
                    if dialogue:
                        style, disp = 'Dialogue', text
                    elif shot.get('voiceType') == 'inner':
                        style = 'Inner'
                        disp = re.sub(r'^[（(]\s*内心\s*[）)]\s*', '', text)
                    else:
                        style, disp = 'Narration', text
                    cues.extend(media.split_subtitle_cues(
                        disp,
                        cursor + win_s,
                        cursor + max(win_s + 0.45, win_e),
                        style=style,
                        max_units=14.0,
                    ))
            cursor += eff_sec
    if cues:
        media.write_ass(target.parent / 'subtitle.ass', cues, width, height)
        filters.append(''.join(order) + f'concat=n={len(sources)}:v=1:a=1[v_raw][a];[v_raw]{fonts.ass_filter("subtitle.ass")}[v]')
    else:
        filters.append(''.join(order) + f'concat=n={len(sources)}:v=1:a=1[v][a]')
    _encode_concat(inputs, filters, target)


def assemble_chapter(sources, target):
    """Concatenate all passage videos of a chapter with smooth scene-boundary fades into one seamless MP4."""
    inputs, filters, order = [], [], []
    n_src = len(sources)
    for index, source in enumerate(sources):
        inputs.extend(('-i', str(source.resolve())))
        metadata = media.probe(source, 'stream=codec_type,width,height:format=duration')
        if index == 0:
            first = next(stream for stream in metadata['streams'] if stream['codec_type'] == 'video')
            width, height = first['width'] // 2 * 2, first['height'] // 2 * 2
        dur = float(metadata.get('format', {}).get('duration', 0) or 0)
        vfade = []
        if index > 0 and dur > 0.8:
            vfade.append('fade=t=in:st=0:d=0.25')
        if index < n_src - 1 and dur > 0.8:
            vfade.append(f'fade=t=out:st={max(0.0, dur - 0.25):.2f}:d=0.25')
        vfade_chain = (',' + ','.join(vfade)) if vfade else ''
        filters.append(
            f'[{index}:v:0]fps=24,scale={width}:{height}:force_original_aspect_ratio=decrease:force_divisible_by=2,'
            f'pad={width}:{height}:(ow-iw)/2:(oh-ih)/2,setsar=1,format=yuv420p{vfade_chain},setpts=PTS-STARTPTS[v{index}]'
        )
        has_audio = any(stream['codec_type'] == 'audio' for stream in metadata['streams'])
        audio = (f'[{index}:a:0]aformat=sample_rates=48000:channel_layouts=stereo'
                 if has_audio else 'anullsrc=r=48000:cl=stereo')
        afade = []
        if index > 0 and dur > 0.8:
            afade.append('afade=t=in:st=0:d=0.20')
        if index < n_src - 1 and dur > 0.8:
            afade.append(f'afade=t=out:st={max(0.0, dur - 0.20):.2f}:d=0.20')
        afade_chain = (',' + ','.join(afade)) if afade else ''
        filters.append(f'{audio}{afade_chain},asetpts=PTS-STARTPTS[a{index}]')
        order.append(f'[v{index}][a{index}]')
    filters.append(''.join(order) + f'concat=n={len(sources)}:v=1:a=1[v][a]')
    _encode_concat(inputs, filters, target)


_CHAPTER_LOCK_GUARD = RLock()
_CHAPTER_LOCKS = {}


def _mastering_enabled():
    return os.environ.get('MASTERING_ENABLED', '1') != '0'


def _assemble_or_master_passage(sources, exported, shots, voice=None, inner_voice=None, shot_seconds=None):
    """Run broadcast mastering by default (MASTERING_ENABLED=1), with automatic fallback to assemble_shots."""
    if _mastering_enabled() and shots:
        try:
            telemetry = mastering.master_shots_to_video(sources, shots, exported)
            return telemetry, ''
        except Exception as exc:
            print(f'[mastering] passage mastering failed, falling back to assemble_shots: {exc}', flush=True)
            assemble_shots(sources, exported, shots=shots, voice=voice, inner_voice=inner_voice, shot_seconds=shot_seconds)
            return None, f'（母带降级基础拼接：{str(exc)[:80]}）'
    assemble_shots(sources, exported, shots=shots, voice=voice, inner_voice=inner_voice, shot_seconds=shot_seconds)
    return None, ''


def maybe_assemble_chapter(chapters, novel_id, number):
    """Automatically master/merge chapter.mp4 when every passage video in a chapter is complete."""
    with _CHAPTER_LOCK_GUARD:
        lock = _CHAPTER_LOCKS.setdefault((novel_id, int(number)), RLock())
    with lock:
        detail = chapters.detail(novel_id, int(number))
        if not detail or not detail['passageCount'] or detail['completedCount'] < detail['passageCount']:
            return False
        chapter_num = int(number)
        sources = [chapters.video_path(novel_id, chapter_num, i) for i in range(1, detail['passageCount'] + 1)]
        if not all(src.is_file() for src in sources):
            return False
        target = chapters.chapter_video_path(novel_id, chapter_num)
        # When MASTERING_ENABLED=1 and raw shot MP4s + job metadata exist for every passage,
        # master the whole chapter in one pass for seamless chapter-wide -16 LUFS & BGM!
        if _mastering_enabled():
            all_raw_sources = []
            all_shots = []
            gen_root = chapters.video_directory(novel_id, chapter_num) / '.generation'
            all_raw_ok = True
            for p_idx in range(1, detail['passageCount'] + 1):
                p_dir = gen_root / str(p_idx)
                job_file = p_dir / 'job.json'
                if not job_file.is_file():
                    all_raw_ok = False
                    break
                try:
                    jdata = json.loads(job_file.read_text(encoding='utf-8'))
                    p_shots = jdata.get('shots') or []
                except Exception:
                    all_raw_ok = False
                    break
                if not p_shots:
                    all_raw_ok = False
                    break
                for s_i, sh in enumerate(p_shots, 1):
                    mp4 = p_dir / f'shot-{s_i:02}.mp4'
                    if not mp4.is_file():
                        all_raw_ok = False
                        break
                    all_raw_sources.append(mp4)
                    all_shots.append(sh)
                if not all_raw_ok:
                    break
            if all_raw_ok and all_raw_sources:
                try:
                    mastering.master_shots_to_video(all_raw_sources, all_shots, target)
                    return True
                except Exception as exc:
                    print(f'[mastering] chapter {chapter_num} mastering failed, falling back to assemble_chapter: {exc}', flush=True)
        assemble_chapter(sources, target)
        return True


class PassageJobs:
    def __init__(self, chapters, worker, sample, comfy_url, ledger=None, comfy_pool=None, scheduler=None):
        self.chapters = chapters
        self.worker = worker
        self.sample = sample
        self.comfy_url = comfy_url
        self.comfy_pool = comfy_pool
        self.ledger = ledger
        self.scheduler = scheduler
        self.lock = RLock()
        self.active = set()

    def _get_scheduler(self):
        with self.lock:
            if self.scheduler is None:
                connect = getattr(self.chapters, 'connect', None)
                self.scheduler = PipelineScheduler(connect)
            return self.scheduler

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

    def qa_report_path(self, key):
        return self.directory(key) / 'qa_report.json'

    def read_qa_report(self, key):
        path = self.qa_report_path(key)
        if not path.is_file():
            return None
        try:
            return json.loads(path.read_text(encoding='utf-8'))
        except (OSError, ValueError):
            return None

    def save_qa_report(self, key, report):
        path = self.qa_report_path(key)
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp = path.with_suffix('.part.json')
        tmp.write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding='utf-8')
        tmp.replace(path)
        return report

    def _shot_ref_assets(self, key, shot):
        novel_id = key[0]
        char_id = (shot.get('characterId') or '').strip()
        voice_char_id = (shot.get('voiceCharId') or char_id or '').strip()
        scene_id = (shot.get('sceneId') or '').strip()
        ref_img = None
        if char_id and self.chapters.characters:
            ref_img = self.chapters.characters.image_path(novel_id, char_id)
            if not ref_img or not ref_img.is_file():
                anchor = self._char_anchor_path(key, char_id)
                ref_img = anchor if anchor.is_file() else None
        scene_img = self._scene_ref_path(key, scene_id)
        voice_ref = None
        if voice_char_id and self.chapters.characters:
            voice_ref = self.chapters.characters.voice_ref_path(novel_id, voice_char_id)
        return ref_img, scene_img, voice_ref

    def _build_qa_envelope(self, key, shot_reports, existing=None):
        existing = existing or {}
        ordered = sorted(shot_reports.values(), key=lambda x: int(x.get('shotIndex') or 0))
        passed_cnt = sum(1 for r in ordered if r.get('passed'))
        failed_cnt = len(ordered) - passed_cnt
        hitl_shots = [r['shotIndex'] for r in ordered if r.get('needsHumanReview') and not r.get('humanApproved')]
        auto_healed = sum(1 for r in ordered if r.get('autoHealed'))
        avg_score = round(sum(r.get('overallScore', 0) for r in ordered) / len(ordered)) if ordered else 100
        status = 'needs_human_review' if hitl_shots else ('warning' if failed_cnt > 0 else 'passed')
        return {
            'novelId': key[0],
            'chapter': int(key[1]),
            'passage': int(key[2]),
            'clipId': f'p{key[1]}-{key[2]}',
            'reworkUrl': f'/novels/{key[0]}/clips/p{key[1]}-{key[2]}',
            'status': status,
            'needsHumanReview': bool(hitl_shots),
            'hitlShots': hitl_shots,
            'humanApproved': bool(existing.get('humanApproved')) and not hitl_shots,
            'humanNote': existing.get('humanNote', ''),
            'totalShots': len(ordered),
            'passedCount': passed_cnt,
            'failedCount': failed_cnt,
            'autoHealedCount': auto_healed,
            'overallScore': avg_score,
            'updatedAt': datetime.now(timezone.utc).isoformat(),
            'shots': ordered,
        }

    def inspect_passage_shots(self, key, shot_index=None, run_attribution=True):
        """Run 5-tool deterministic Critic QA on rendered shots of a passage (works offline on CPU)."""
        folder = self.directory(key)
        draft = self.chapters.draft(*key, 'get') or {}
        job_state = self.read(key) or {}
        shots = list(draft.get('shots') or job_state.get('shots') or [])
        shot_files = sorted(folder.glob('shot-[0-9][0-9].mp4')) if folder.is_dir() else []
        if not shot_files:
            raise ChapterError('该片段尚未生成镜头视频，无法执行质检。')

        existing = self.read_qa_report(key) or {}
        by_idx = {int(item['shotIndex']): item for item in (existing.get('shots') or []) if item.get('shotIndex')}
        rework_approved = {}
        rework_state_file = folder / 'rework' / 'state.json'
        if rework_state_file.is_file():
            try:
                rework_approved = json.loads(rework_state_file.read_text(encoding='utf-8')).get('approved') or {}
            except (OSError, ValueError):
                rework_approved = {}

        for video_file in shot_files:
            m = re.search(r'shot-(\d+)\.mp4$', video_file.name)
            if not m:
                continue
            idx = int(m.group(1))
            if shot_index is not None and idx != int(shot_index):
                continue
            approved_ver = rework_approved.get(str(idx))
            target_video = video_file
            if approved_ver:
                cand_src = folder / 'rework' / approved_ver / 'source.mp4'
                if cand_src.is_file():
                    target_video = cand_src
            shot = shots[idx - 1] if 1 <= idx <= len(shots) else {'index': idx}
            shot_with_idx = {**shot, 'index': idx}
            ref_img, scene_img, voice_ref = self._shot_ref_assets(key, shot_with_idx)
            rep = critic_qa.inspect_shot(
                target_video, shot=shot_with_idx,
                ref_image=ref_img, scene_image=scene_img, voice_ref=voice_ref,
            )
            rep['characterId'] = shot_with_idx.get('characterId', '')
            rep['sceneId'] = shot_with_idx.get('sceneId', '')
            rep['dialogue'] = shot_with_idx.get('dialogue', '')
            if run_attribution and not rep['passed']:
                rep['attribution'] = critic_qa.diagnose_and_rewrite(
                    rep, shot_with_idx, agent=self.chapters.agent,
                )
            else:
                rep['attribution'] = {
                    'engine': 'none', 'rootCause': '全部感知指标通过质检。', 'action': 'pass',
                }
            prev = by_idx.get(idx) or {}
            rep['retryCount'] = prev.get('retryCount', 0)
            rep['autoHealed'] = prev.get('autoHealed', False)
            rep['needsHumanReview'] = (not rep['passed']) and (not prev.get('humanApproved'))
            rep['humanApproved'] = bool(prev.get('humanApproved')) if not rep['passed'] else False
            rep['history'] = prev.get('history', [])
            by_idx[idx] = rep

        envelope = self._build_qa_envelope(key, by_idx, existing=existing)
        with self.lock:
            return self.save_qa_report(key, envelope)

    def approve_hitl(self, key, note=''):
        """Human-in-the-Loop sign-off: clear suspension and assemble passage/chapter if pending."""
        with self.lock:
            existing = self.read_qa_report(key)
            if not existing:
                raise ChapterError('该片段暂无质检记录。')
            now = datetime.now(timezone.utc).isoformat()
            for item in existing.get('shots') or []:
                if item.get('needsHumanReview'):
                    item['needsHumanReview'] = False
                    item['humanApproved'] = True
                    item['humanApprovedAt'] = now
            existing['needsHumanReview'] = False
            existing['hitlShots'] = []
            existing['humanApproved'] = True
            existing['humanApprovedAt'] = now
            existing['humanNote'] = str(note or '').strip()[:240]
            existing['status'] = 'approved'
            existing['updatedAt'] = now
            self.save_qa_report(key, existing)

            job = self.read(key)
            folder = self.directory(key)
            if job and not self.chapters.video_path(*key).is_file():
                sources = [folder / f'shot-{i:02}.mp4' for i in range(1, len(job.get('shots') or []) + 1)]
                if sources and all(s.is_file() for s in sources):
                    exported = folder / 'export.mp4'
                    telemetry, fb_note = _assemble_or_master_passage(
                        sources, exported, shots=job['shots'],
                        voice=job.get('voice'), inner_voice=job.get('innerVoice'),
                        shot_seconds=job.get('shotSeconds', media.SHOT_SECONDS),
                    )
                    if telemetry:
                        existing['masteringTelemetry'] = telemetry
                        self.save_qa_report(key, existing)
                    with exported.open('rb') as stream:
                        try:
                            self.chapters.save_video(*key, exported.stat().st_size, stream)
                        except ChapterError:
                            if not self.chapters.video_path(*key).is_file():
                                raise
                    merged = maybe_assemble_chapter(self.chapters, key[0], key[1])
                    self.update(
                        key, job, status='ready',
                        message='人工确认放行，片段已合片' + fb_note + ('（整章已自动合成）。' if merged else '。'),
                    )
            return existing

    def qa_summary(self, novel_id=None):
        """Aggregate all saved qa_report.json across novels for the Console QC Dashboard."""
        data_novels = self.chapters.novel_directory('x').parent
        reports = []
        if data_novels.is_dir():
            for n_dir in sorted(data_novels.iterdir()):
                if not n_dir.is_dir():
                    continue
                if novel_id and n_dir.name != novel_id:
                    continue
                pv_root = n_dir / 'passage_videos'
                if not pv_root.is_dir():
                    continue
                for report_file in sorted(pv_root.glob('*/.generation/*/qa_report.json')):
                    try:
                        reports.append(json.loads(report_file.read_text(encoding='utf-8')))
                    except (OSError, ValueError):
                        continue
        reports.sort(key=lambda r: (-int(r.get('chapter', 0)), int(r.get('passage', 0))))
        total_shots = sum(r.get('totalShots', 0) for r in reports)
        passed_shots = sum(r.get('passedCount', 0) for r in reports)
        failed_shots = sum(r.get('failedCount', 0) for r in reports)
        auto_healed = sum(r.get('autoHealedCount', 0) for r in reports)
        hitl_pending = sum(1 for r in reports if r.get('needsHumanReview'))
        avg_score = round(sum(r.get('overallScore', 0) for r in reports) / len(reports)) if reports else 0
        return {
            'engines': critic_qa.engine_capabilities(),
            'thresholds': critic_qa.DEFAULT_THRESHOLDS,
            'maxRetries': critic_qa.MAX_CRITIC_RETRIES,
            'totalPassages': len(reports),
            'totalShots': total_shots,
            'passedShots': passed_shots,
            'failedShots': failed_shots,
            'autoHealedCount': auto_healed,
            'hitlPending': hitl_pending,
            'passRate': round((passed_shots / total_shots) * 100, 1) if total_shots else 0.0,
            'avgScore': avg_score,
            'passages': reports,
        }

    def _run_shot_chain(self, key, job, folder, template, roles, chain):
        total = len(job['shots'])
        qa_enabled = os.environ.get('QA_ENABLED', '1') != '0'
        max_retries = max(0, int(critic_qa.MAX_CRITIC_RETRIES))
        for index in chain:
            shot = job['shots'][index - 1]
            source = folder / f'shot-{index:02}.mp4'
            frame_info = self.first_frame(key, job, folder, index) if not source.is_file() else (None, 'i2v')
            first, wf_mode = frame_info if isinstance(frame_info, tuple) else (frame_info, 'i2v')
            self.update(key, job, status='running', message=f'正在处理镜头 {index}/{total}。')
            freshly_rendered = False
            if not source.is_file():
                self.render_shot(key, job, shot, template, roles, first, source, index, wf_mode=wf_mode)
                freshly_rendered = True
            char_id = shot.get('characterId')
            if char_id:
                self._maybe_cache_character_anchor(key, char_id, source)
                if (shot.get('dialogue') or '').strip() and self.chapters.characters:
                    with self.lock:
                        self.chapters.characters.cache_voice_ref_from_video(key[0], char_id, source)

            # Tool-Augmented Multimodal Critic Self-Check + DeepSeek Attribution Retry Loop
            if qa_enabled and freshly_rendered and source.is_file():
                history = []
                retry_count = 0
                auto_healed = False
                shot_rep = None
                for qa_attempt in range(max_retries + 1):
                    self.update(key, job, status='running', message=f'镜头 {index}/{total} 正在执行 5 维感知质检…')
                    shot_with_idx = {**shot, 'index': index}
                    ref_img, scene_img, voice_ref = self._shot_ref_assets(key, shot_with_idx)
                    shot_rep = critic_qa.inspect_shot(
                        source, shot=shot_with_idx,
                        ref_image=ref_img, scene_image=scene_img, voice_ref=voice_ref,
                    )
                    shot_rep['characterId'] = shot.get('characterId', '')
                    shot_rep['sceneId'] = shot.get('sceneId', '')
                    shot_rep['dialogue'] = shot.get('dialogue', '')
                    if shot_rep['passed']:
                        if qa_attempt > 0:
                            auto_healed = True
                        shot_rep['attribution'] = {'engine': 'none', 'rootCause': '全部感知指标通过质检。', 'action': 'pass'}
                        break
                    attr = critic_qa.diagnose_and_rewrite(shot_rep, shot_with_idx, agent=self.chapters.agent)
                    shot_rep['attribution'] = attr
                    history.append({
                        'attempt': qa_attempt + 1,
                        'failedChecks': shot_rep['failedChecks'],
                        'overallScore': shot_rep['overallScore'],
                        'rootCause': attr.get('rootCause', ''),
                        'action': attr.get('action', ''),
                    })
                    if qa_attempt >= max_retries or attr.get('action') == 'human_review' or not self._can_generate():
                        break
                    # Apply DeepSeek / Critic rewritten prompt & duration, bump attempt seed, re-render shot
                    retry_count += 1
                    if attr.get('revisedPrompt'):
                        shot['prompt'] = attr['revisedPrompt']
                    if attr.get('revisedH3Prompt'):
                        shot['h3Prompt'] = attr['revisedH3Prompt']
                    if attr.get('suggestedDuration'):
                        shot['duration'] = int(attr['suggestedDuration'])
                    with self.lock:
                        cloud = dict(job['cloud'].setdefault(str(index), {'attempt': 1}))
                        cloud['attempt'] = int(cloud.get('attempt', 1)) + 1
                        cloud.pop('promptId', None)
                        job['cloud'][str(index)] = cloud
                        self.save(key, job)
                    source.unlink(missing_ok=True)
                    failed_label = '、'.join(shot_rep['failedChecks'])
                    self.update(
                        key, job, status='running',
                        message=f'镜头 {index}/{total} 质检预警（{failed_label}），DeepSeek 归因改写并自动重拍（第 {retry_count}/{max_retries} 次）…',
                    )
                    self.render_shot(key, job, shot, template, roles, first, source, index, wf_mode=wf_mode)

                if shot_rep is not None:
                    shot_rep['retryCount'] = retry_count
                    shot_rep['autoHealed'] = auto_healed
                    shot_rep['needsHumanReview'] = not shot_rep['passed']
                    shot_rep['humanApproved'] = False
                    shot_rep['history'] = history
                    with self.lock:
                        existing_qa = self.read_qa_report(key) or {}
                        by_idx = {int(item['shotIndex']): item for item in (existing_qa.get('shots') or []) if item.get('shotIndex')}
                        by_idx[index] = shot_rep
                        self.save_qa_report(key, self._build_qa_envelope(key, by_idx, existing=existing_qa))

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

    def _resolve_t2i_url(self):
        if self.comfy_pool and self.comfy_pool.enabled:
            return self.comfy_pool.primary_url()
        return self.comfy_url

    def compute_missing_assets(self, novel_id, draft):
        """Compute missing fixed scene plates & character portraits (and ensure character metadata)."""
        missing_scenes = []
        missing_chars = []
        if not isinstance(draft, dict):
            return {'scenes': missing_scenes, 'characters': missing_chars}

        scenes_dir = self.chapters.novel_directory(novel_id) / 'scenes'
        scenes_dir.mkdir(parents=True, exist_ok=True)

        scene_prompts = {}
        for item in (draft.get('scenes') or []):
            if not isinstance(item, dict):
                continue
            sid = re.sub(r'[^a-zA-Z0-9_-]+', '_', str(item.get('id') or '').strip().lower()).strip('_')[:48]
            prompt = str(item.get('prompt') or '').strip()
            if sid and prompt:
                scene_prompts[sid] = prompt
        for shot in (draft.get('shots') or []):
            sid = re.sub(r'[^a-zA-Z0-9_-]+', '_', str(shot.get('sceneId') or '').strip().lower()).strip('_')[:48]
            if sid and sid not in scene_prompts:
                cn_scene = str(shot.get('scene') or '').strip()
                if cn_scene:
                    scene_prompts[sid] = (
                        f'Photorealistic cinematic wide-angle establishing interior/exterior shot: {cn_scene}. '
                        'Completely empty environment with NO people, natural cinematic film lighting, 8k raw photo.'
                    )

        for sid, prompt in scene_prompts.items():
            target = scenes_dir / f'{sid}.png'
            if target.is_file() and target.stat().st_size > 4000:
                continue
            missing_scenes.append((sid, prompt, target))

        if self.chapters.characters:
            char_prompts = {}
            for nc in (draft.get('newCharacters') or []):
                if not isinstance(nc, dict):
                    continue
                ensured = self.chapters.characters.ensure(
                    novel_id, nc.get('id'), nc.get('name'), nc.get('appearance'),
                )
                if not ensured:
                    continue
                cid = ensured['id']
                pp = str(nc.get('portraitPrompt') or '').strip()
                if not pp:
                    pp = (
                        f'Photorealistic studio medium close-up portrait of {ensured["name"]}, '
                        f'{ensured["appearance"]}, facing camera, plain seamless neutral light gray background, '
                        'no furniture, no props, no text, sharp focus.'
                    )
                char_prompts[cid] = pp

            for shot in (draft.get('shots') or []):
                cid = (shot.get('characterId') or '').strip()
                if cid and cid not in char_prompts:
                    info = self.chapters.characters.get(novel_id, cid)
                    if info and not info.get('imageUrl'):
                        char_prompts[cid] = (
                            f'Photorealistic studio medium close-up portrait of {info["name"]}, '
                            f'{info["appearance"]}, facing camera, plain seamless neutral light gray background, '
                            'no furniture, no props, no text, sharp focus.'
                        )

            chars_dir = self.chapters.characters.directory(novel_id)
            chars_dir.mkdir(parents=True, exist_ok=True)
            for cid, prompt in char_prompts.items():
                info = self.chapters.characters.get(novel_id, cid)
                if not info or info.get('imageUrl'):
                    continue
                filename = f'{cid}.png'
                target = chars_dir / filename
                missing_chars.append((cid, info['name'], prompt, target, filename))

        return {'scenes': missing_scenes, 'characters': missing_chars}

    def _generate_single_scene_asset(self, novel_id, base_url, sid, prompt, target, status_cb=None):
        if target.is_file() and target.stat().st_size > 4000:
            return False
        if status_cb:
            status_cb(f'正在调用 Z-Image-Turbo 自动生成固定场景底图：{sid}…')
        try:
            media.generate_ref_image(base_url, prompt, target, width=1344, height=768, prefix=f't2i/scene_{sid}')
            store = storage.default_store()
            store.put_file_async(store.key_for_scene(novel_id, target.name), target, 'image/png')
            return True
        except Exception as err:
            print(f'[v5-auto] scene {sid} generation skipped: {err}', flush=True)
            return False

    def _generate_single_char_asset(self, novel_id, base_url, cid, name, prompt, target, filename, status_cb=None):
        if not (target.is_file() and target.stat().st_size > 4000):
            if status_cb:
                status_cb(f'正在调用 Z-Image-Turbo 自动生成新角色参考立绘：{name}…')
            try:
                media.generate_ref_image(
                    base_url, prompt, target, width=832, height=1216, prefix=f't2i/char_{cid}',
                )
            except Exception as err:
                print(f'[v5-auto] character {cid} portrait skipped: {err}', flush=True)
                return False
        if target.is_file() and target.stat().st_size > 4000:
            with self.lock:
                self.chapters.characters.attach_local_image(novel_id, cid, filename)
            store = storage.default_store()
            store.put_file_async(store.key_for_character(novel_id, filename), target, 'image/png')
            return True
        return False

    def ensure_v5_assets(self, novel_id, draft, status_cb=None):
        """Auto-generate missing fixed scene plates and new character reference portraits via Z-Image-Turbo."""
        if not isinstance(draft, dict) or not self._can_generate():
            return {'generatedScenes': [], 'generatedCharacters': []}
        base_url = self._resolve_t2i_url()
        if not base_url:
            return {'generatedScenes': [], 'generatedCharacters': []}

        missing = self.compute_missing_assets(novel_id, draft)
        generated_scenes = []
        generated_chars = []
        for sid, prompt, target in missing['scenes']:
            if self._generate_single_scene_asset(novel_id, base_url, sid, prompt, target, status_cb=status_cb):
                generated_scenes.append(sid)
        for cid, name, prompt, target, filename in missing['characters']:
            if self._generate_single_char_asset(novel_id, base_url, cid, name, prompt, target, filename, status_cb=status_cb):
                generated_chars.append(cid)
        return {'generatedScenes': generated_scenes, 'generatedCharacters': generated_chars}

    def _process_via_scheduler(self, key, job, folder, template, roles, current_draft):
        """Stage 2 parallel DAG execution: GPU render / CPU QA & tail_frame / API attribution overlap."""
        sched = self._get_scheduler()
        novel_id, chapter, passage = key
        total = len(job['shots'])
        qa_enabled = os.environ.get('QA_ENABLED', '1') != '0'
        max_retries = max(0, int(critic_qa.MAX_CRITIC_RETRIES))
        reseed_first = os.environ.get('RETRY_RESEED_FIRST', '1') != '0'
        run_prefix = f'{novel_id}:ch{chapter}:p{passage}:{job["id"]}'

        # 1. Submit missing scene & character asset tasks onto GPU (model_family='zimage')
        scene_task_ids = {}
        char_task_ids = {}
        base_url = self._resolve_t2i_url()
        if base_url:
            missing = self.compute_missing_assets(novel_id, current_draft)
            for sid, prompt, target in missing['scenes']:
                tid = f'{run_prefix}:asset:scene:{sid}'
                scene_task_ids[sid] = tid
                sched.submit(
                    Task(
                        id=tid, kind='assets', lane=Lane.GPU,
                        priority=(chapter, passage, 0, 0),
                        model_family='zimage',
                        payload={'novelId': novel_id, 'sceneId': sid},
                    ),
                    fn=lambda _t, s=sid, p=prompt, tg=target: self._generate_single_scene_asset(
                        novel_id, base_url, s, p, tg,
                        status_cb=lambda msg: self.update(key, job, status='running', message=msg),
                    ),
                )
            for cid, name, prompt, target, filename in missing['characters']:
                tid = f'{run_prefix}:asset:char:{cid}'
                char_task_ids[cid] = tid
                sched.submit(
                    Task(
                        id=tid, kind='assets', lane=Lane.GPU,
                        priority=(chapter, passage, 0, 1),
                        model_family='zimage',
                        payload={'novelId': novel_id, 'characterId': cid},
                    ),
                    fn=lambda _t, c=cid, nm=name, p=prompt, tg=target, fnm=filename: self._generate_single_char_asset(
                        novel_id, base_url, c, nm, p, tg, fnm,
                        status_cb=lambda msg: self.update(key, job, status='running', message=msg),
                    ),
                )

        # 2. Compute continue-chain predecessor mapping
        chains = self._dependency_chains(key, job)
        continue_prev = {}
        for chain in chains:
            for pos in range(1, len(chain)):
                continue_prev[chain[pos]] = chain[pos - 1]

        shot_state = {}
        state_lock = RLock()
        state_errors = []

        def tail_task_id(idx):
            return f'{run_prefix}:s{idx:02d}:tail'

        def finish_shot_tail(idx, shot, source):
            tail = folder / f'shot-{idx:02}-last.png'
            if not tail.is_file() and source.is_file():
                media.extract_frame(source, tail, shot_seconds=_shot_duration(shot, job.get('shotSeconds', media.SHOT_SECONDS)))
            done = sum(1 for i in range(1, total + 1) if (folder / f'shot-{i:02}.mp4').is_file())
            self.update(key, job, completed=max(job['completed'], done))
            with state_lock:
                shot_state[idx] = 'done'

        def save_shot_qa(idx, shot_rep):
            with self.lock:
                existing_qa = self.read_qa_report(key) or {}
                by_idx = {int(item['shotIndex']): item for item in (existing_qa.get('shots') or []) if item.get('shotIndex')}
                by_idx[idx] = shot_rep
                self.save_qa_report(key, self._build_qa_envelope(key, by_idx, existing=existing_qa))

        def cache_passed_char_assets(shot, source):
            char_id = shot.get('characterId')
            if char_id and source.is_file():
                self._maybe_cache_character_anchor(key, char_id, source)
                if (shot.get('dialogue') or '').strip() and self.chapters.characters:
                    with self.lock:
                        self.chapters.characters.cache_voice_ref_from_video(key[0], char_id, source)

        def submit_tail(idx, shot, source, deps=()):
            sched.submit(
                Task(
                    id=tail_task_id(idx), kind='tail_frame', lane=Lane.CPU,
                    priority=(chapter, passage, idx, -3),
                    deps=list(deps),
                    payload={'shotIndex': idx},
                ),
                fn=lambda _t, i=idx, sh=shot, src=source: finish_shot_tail(i, sh, src),
                on_fail=lambda _t, exc, i=idx: _record_failure(i, exc),
            )

        def _record_failure(idx, exc):
            with state_lock:
                shot_state[idx] = 'failed'
                state_errors.append((idx, exc))

        def schedule_shot_render(idx, attempt, deps, priority_boost=0, history=None):
            shot = job['shots'][idx - 1]
            source = folder / f'shot-{idx:02}.mp4'
            hist = list(history or [])
            render_tid = f'{run_prefix}:s{idx:02d}:render:a{attempt}'

            def _do_render(_t):
                if source.is_file() and attempt == 0:
                    return {'freshly_rendered': False, 'wf_mode': 'i2v', 'first': None}
                frame_info = self.first_frame(key, job, folder, idx)
                first, wf_mode = frame_info if isinstance(frame_info, tuple) else (frame_info, 'i2v')
                self.update(key, job, status='running', message=f'正在渲染镜头 {idx}/{total}（并行调度）…')
                self.render_shot(key, job, shot, template, roles, first, source, idx, wf_mode=wf_mode)
                return {'freshly_rendered': True, 'wf_mode': wf_mode, 'first': first}

            def _after_render(_t, res):
                freshly = bool((res or {}).get('freshly_rendered'))
                if not qa_enabled or not freshly or not source.is_file():
                    cache_passed_char_assets(shot, source)
                    submit_tail(idx, shot, source)
                    return

                qa_tid = f'{run_prefix}:s{idx:02d}:qa:a{attempt}'

                def _do_qa(_qt):
                    self.update(key, job, status='running', message=f'镜头 {idx}/{total} 正在 CPU 通道执行多维感知质检…')
                    shot_with_idx = {**shot, 'index': idx}
                    ref_img, scene_img, voice_ref = self._shot_ref_assets(key, shot_with_idx)
                    shot_rep = critic_qa.inspect_shot(
                        source, shot=shot_with_idx,
                        ref_image=ref_img, scene_image=scene_img, voice_ref=voice_ref,
                    )
                    shot_rep['characterId'] = shot.get('characterId', '')
                    shot_rep['sceneId'] = shot.get('sceneId', '')
                    shot_rep['dialogue'] = shot.get('dialogue', '')
                    return shot_rep

                def _after_qa(_qt, shot_rep):
                    if shot_rep['passed']:
                        shot_rep['attribution'] = {'engine': 'none', 'rootCause': '全部感知指标通过质检。', 'action': 'pass'}
                        shot_rep['retryCount'] = attempt
                        shot_rep['autoHealed'] = attempt > 0
                        shot_rep['needsHumanReview'] = False
                        shot_rep['humanApproved'] = False
                        shot_rep['history'] = hist
                        cache_passed_char_assets(shot, source)
                        save_shot_qa(idx, shot_rep)
                        submit_tail(idx, shot, source)
                        return

                    # Attempt 1: reseed-first (skip DeepSeek prompt rewrite on first retry)
                    if attempt == 0 and reseed_first and max_retries > 0 and self._can_generate():
                        attr = {
                            'engine': 'reseed_first',
                            'rootCause': f'首次质检未过（{"、".join(shot_rep["failedChecks"])}），先换 seed 重拍。',
                            'action': 'reseed_retry',
                        }
                        shot_rep['attribution'] = attr
                        hist.append({
                            'attempt': attempt + 1,
                            'failedChecks': shot_rep['failedChecks'],
                            'overallScore': shot_rep['overallScore'],
                            'rootCause': attr['rootCause'],
                            'action': attr['action'],
                        })
                        with self.lock:
                            cloud = dict(job['cloud'].setdefault(str(idx), {'attempt': 1}))
                            cloud['attempt'] = int(cloud.get('attempt', 1)) + 1
                            cloud.pop('promptId', None)
                            job['cloud'][str(idx)] = cloud
                            self.save(key, job)
                        source.unlink(missing_ok=True)
                        self.update(
                            key, job, status='running',
                            message=f'镜头 {idx}/{total} 质检未过，先换 seed 重拍（第 {attempt + 1}/{max_retries} 次）…',
                        )
                        schedule_shot_render(idx, attempt + 1, deps=[], priority_boost=-2, history=hist)
                        return

                    # Submit DeepSeek / rule attribution onto API lane
                    attr_tid = f'{run_prefix}:s{idx:02d}:attr:a{attempt}'

                    def _do_attr(_at):
                        return critic_qa.diagnose_and_rewrite(shot_rep, {**shot, 'index': idx}, agent=self.chapters.agent)

                    def _after_attr(_at, attr):
                        shot_rep['attribution'] = attr
                        hist.append({
                            'attempt': attempt + 1,
                            'failedChecks': shot_rep['failedChecks'],
                            'overallScore': shot_rep['overallScore'],
                            'rootCause': attr.get('rootCause', ''),
                            'action': attr.get('action', ''),
                        })
                        if attempt >= max_retries or attr.get('action') == 'human_review' or not self._can_generate():
                            shot_rep['retryCount'] = attempt
                            shot_rep['autoHealed'] = False
                            shot_rep['needsHumanReview'] = True
                            shot_rep['humanApproved'] = False
                            shot_rep['history'] = hist
                            save_shot_qa(idx, shot_rep)
                            with state_lock:
                                shot_state[idx] = 'blocked_hitl'
                            sched.mark_blocked_hitl(tail_task_id(idx), f'shot {idx} exceeded QA retries')
                            return

                        if attr.get('revisedPrompt'):
                            shot['prompt'] = attr['revisedPrompt']
                        if attr.get('revisedH3Prompt'):
                            shot['h3Prompt'] = attr['revisedH3Prompt']
                        if attr.get('suggestedDuration'):
                            shot['duration'] = int(attr['suggestedDuration'])
                        with self.lock:
                            cloud = dict(job['cloud'].setdefault(str(idx), {'attempt': 1}))
                            cloud['attempt'] = int(cloud.get('attempt', 1)) + 1
                            cloud.pop('promptId', None)
                            job['cloud'][str(idx)] = cloud
                            self.save(key, job)
                        source.unlink(missing_ok=True)
                        failed_label = '、'.join(shot_rep['failedChecks'])
                        self.update(
                            key, job, status='running',
                            message=f'镜头 {idx}/{total} 质检预警（{failed_label}），DeepSeek 归因改写并重拍（第 {attempt + 1}/{max_retries} 次）…',
                        )
                        schedule_shot_render(idx, attempt + 1, deps=[], priority_boost=-2, history=hist)

                    sched.submit(
                        Task(
                            id=attr_tid, kind='attribute', lane=Lane.API,
                            priority=(chapter, passage, idx, -2),
                            payload={'shotIndex': idx, 'attempt': attempt},
                        ),
                        fn=_do_attr,
                        on_done=_after_attr,
                        on_fail=lambda _t, exc, i=idx: _record_failure(i, exc),
                    )

                sched.submit(
                    Task(
                        id=qa_tid, kind='qa', lane=Lane.CPU,
                        priority=(chapter, passage, idx, -1),
                        payload={'shotIndex': idx, 'attempt': attempt},
                    ),
                    fn=_do_qa,
                    on_done=_after_qa,
                    on_fail=lambda _t, exc, i=idx: _record_failure(i, exc),
                )

            sched.submit(
                Task(
                    id=render_tid, kind='render', lane=Lane.GPU,
                    priority=(chapter, passage, idx, priority_boost),
                    deps=list(deps),
                    model_family='h3',
                    payload={'shotIndex': idx, 'attempt': attempt},
                ),
                fn=_do_render,
                on_done=_after_render,
                on_fail=lambda _t, exc, i=idx: _record_failure(i, exc),
            )

        # 3. Kick off all shots whose dependencies are ready; continue shots depend on prev tail_frame
        for idx in range(1, total + 1):
            shot = job['shots'][idx - 1]
            deps = []
            sid = re.sub(r'[^a-zA-Z0-9_-]+', '_', str(shot.get('sceneId') or '').strip().lower()).strip('_')[:48]
            cid = (shot.get('characterId') or '').strip()
            if sid in scene_task_ids:
                deps.append(scene_task_ids[sid])
            if cid in char_task_ids:
                deps.append(char_task_ids[cid])
            if idx in continue_prev:
                deps.append(tail_task_id(continue_prev[idx]))
            with state_lock:
                shot_state[idx] = 'pending'
            schedule_shot_render(idx, attempt=0, deps=deps)

        # 4. Wait via scheduler Condition (zero sleep-polling) until every shot reaches a terminal state
        def _all_settled(_s):
            with state_lock:
                for idx in range(1, total + 1):
                    st = shot_state.get(idx)
                    if st in ('done', 'failed', 'blocked_hitl'):
                        continue
                    # If this shot depends on a failed/hitl predecessor, mark it unblocked-blocked
                    prev_idx = continue_prev.get(idx)
                    if prev_idx is not None and shot_state.get(prev_idx) in ('failed', 'blocked_hitl'):
                        shot_state[idx] = shot_state[prev_idx]
                        continue
                    return False
                return True

        sched.wait(_all_settled)
        if state_errors:
            _, err = state_errors[0]
            raise err

    def process(self, key, job):
        folder = self.directory(key)
        state, message = 'failed', '生成任务已中断，请继续原任务。'
        try:
            if not self.chapters.video_path(*key).is_file():
                current_draft = self.chapters.draft(*key, 'get') or {'shots': job.get('shots') or []}
                template = json.loads((self.sample / 'workflow.json').read_text(encoding='utf-8'))
                roles = media.workflow_roles(template)
                if _scheduler_enabled():
                    self._process_via_scheduler(key, job, folder, template, roles, current_draft)
                else:
                    self.ensure_v5_assets(
                        key[0],
                        current_draft,
                        status_cb=lambda msg: self.update(key, job, status='running', message=msg),
                    )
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
                qa_state = self.read_qa_report(key)
                if qa_state and qa_state.get('needsHumanReview'):
                    bad_list = '、'.join(f'#{i:02d}' for i in (qa_state.get('hitlShots') or []))
                    state = 'needs_human_review'
                    message = f'镜头 {bad_list} 超过自动重拍上限，已触发 Human-in-the-Loop 挂起，请前往单镜返工台确认后放行合片。'
                    return
                sources = [folder / f'shot-{i:02}.mp4' for i in range(1, len(job['shots']) + 1)]
                self.update(key, job, message='正在执行广播级母带混音与合片…' if _mastering_enabled() else '正在合并镜头。')
                exported = folder / 'export.mp4'
                fb_note = ''
                if not exported.is_file():
                    telemetry, fb_note = _assemble_or_master_passage(
                        sources, exported, shots=job['shots'],
                        voice=job.get('voice'), inner_voice=job.get('innerVoice'),
                        shot_seconds=job.get('shotSeconds', media.SHOT_SECONDS),
                    )
                    if telemetry:
                        with self.lock:
                            qa_rep = self.read_qa_report(key) or self._build_qa_envelope(key, {})
                            qa_rep['masteringTelemetry'] = telemetry
                            self.save_qa_report(key, qa_rep)
                with exported.open('rb') as stream:
                    try:
                        self.chapters.save_video(*key, exported.stat().st_size, stream)
                    except ChapterError:
                        if not self.chapters.video_path(*key).is_file():
                            raise
            merged = maybe_assemble_chapter(self.chapters, key[0], key[1])
            state, message = 'ready', ('片段成片已完成，整章完整视频已自动合成。' if merged else '成片已完成。') + (fb_note if 'fb_note' in locals() else '')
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
        ref_audio = None
        extra_scene_ref = None
        guide_kf_path = None
        char_id = shot.get('characterId')
        scene_id = (shot.get('sceneId') or '').strip()
        scene_ref = self._scene_ref_path(key, scene_id)
        is_broll = scene_id.lower().startswith(('broll_', 'concept_', 'vision_'))
        has_dialogue = bool((shot.get('dialogue') or '').strip())
        if char_id and self.chapters.characters:
            char_info = self.chapters.characters.get(key[0], char_id)

        # Stage 6 (Optional KEYFRAME_FIRST=1): pre-compose & Z-Image img2img fuse exact 1344x768 opening frame
        used_keyframe = False
        if (
            keyframe.is_enabled()
            and first
            and scene_ref
            and char_id
            and (not is_broll)
            and wf_mode == 'ref2v'
        ):
            base_t2i = self._resolve_t2i_url()
            if base_t2i:
                placement = shot.get('placement')
                kf_target = keyframe.keyframe_cache_path(
                    self.chapters.novel_directory(key[0]), scene_id, char_id, placement=placement,
                )
                kf_prompt = (
                    f'Cinematic 35mm film still of {(char_info or {}).get("name", "character")} inside scene {scene_id}, '
                    'natural cohesive lighting, seamless integration, realistic shadows, sharp focus, clean raw camera frame.'
                )
                built_kf = keyframe.build_keyframe(
                    base_t2i, scene_ref, first, kf_prompt, kf_target, placement=placement,
                )
                if built_kf is not None:
                    used_keyframe = True
                    if has_dialogue:
                        # Dialogue shot: ref_image_1 = composed keyframe, ref_image_2 = original portrait, + optional H3 AddGuide
                        extra_scene_ref = first
                        first = built_kf
                        guide_kf_path = built_kf
                    else:
                        # Silent/reaction shot: pixel-exact I2V first_frame lock!
                        first = built_kf
                        extra_scene_ref = None
                        wf_mode = 'i2v'

        if not used_keyframe:
            if not first and scene_ref:
                first = scene_ref
                wf_mode = 'ref2v'
            elif first and wf_mode == 'ref2v' and scene_ref:
                extra_scene_ref = scene_ref
        h3_raw = (shot.get('h3Prompt') or '').strip()
        is_native_inner = (
            shot.get('voiceType') == 'inner'
            and (not is_broll)
            and bool(shot.get('nativeInnerAudio'))
        )
        voice_char_id = (shot.get('voiceCharId') or char_id or '').strip()
        if wf_mode == 'ref2v' and voice_char_id and self.chapters.characters and (
            has_dialogue or is_native_inner
        ):
            ref_audio = self.chapters.characters.voice_ref_path(key[0], voice_char_id)
        prompt = media.compose_h3_prompt(
            shot, shot['prompt'], char_info, wf_mode=wf_mode, first_frame=first,
            has_ref_audio=bool(ref_audio), has_scene_ref=bool(extra_scene_ref),
        )
        if used_keyframe and wf_mode == 'ref2v':
            kf_anchor_note = (
                '<Picture 1> is the exact opening composition: keep camera angle, background architecture, '
                'lighting, and character placement unchanged; <Picture 2> is the identity reference for <Subject 1>.\n'
            )
            if 'subject_definitions:\n' in prompt:
                prompt = prompt.replace('subject_definitions:\n', 'subject_definitions:\n' + kf_anchor_note, 1)
            else:
                prompt = kf_anchor_note + prompt
        seed_val = int(job['id'][:16], 16) + index + cloud['attempt']
        dur = _shot_duration(shot, job.get('shotSeconds', media.SHOT_SECONDS))
        ref_assets = [asset for asset in (first, extra_scene_ref, ref_audio) if asset]
        fp = build_fingerprint(wf_mode, prompt, seed_val, dur, 'fast', ref_assets)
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
                uploaded_scene = (
                    media.upload_file(base, extra_scene_ref, upload_name=f'scene_{scene_id}{extra_scene_ref.suffix.lower()}')
                    if extra_scene_ref else None
                )
                uploaded_audio = (
                    media.upload_file(base, ref_audio, upload_name=f'{voice_char_id}_voice{ref_audio.suffix.lower()}')
                    if ref_audio else None
                )
                shot_label = f'第{key[1]}章第{key[2]}个片段第{index:02d}镜头'
                workflow = media.make_workflow(
                    template, roles, {'prompt': prompt, 'name': shot_label},
                    uploaded, job['id'], seed_val, mode=wf_mode, duration=dur,
                    uploaded_audio=uploaded_audio,
                    extra_ref_images=[uploaded_scene] if uploaded_scene else None,
                    guide_first_frame=uploaded if guide_kf_path else None,
                )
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
    """End-to-end chapter automation with API-lane storyboard prefetch & parallel GPU/CPU scheduling."""

    def __init__(self, chapters, passage_jobs):
        self.chapters = chapters
        self.passage_jobs = passage_jobs
        self.executor = ThreadPoolExecutor(max_workers=4)
        self.lock = RLock()
        self.jobs = {}

    def start_many(self, novel_id, chapters, voice=None, inner_voice=None):
        """Queue multiple chapters sequentially-prioritized into the shared scheduler (e.g. E02 = [4,5,6])."""
        results = {}
        for ch in chapters:
            results[int(ch)] = self.start(novel_id, int(ch), voice=voice, inner_voice=inner_voice)
        return results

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

    def _run_scheduled(self, novel_id, chapter, total, voice=None, inner_voice=None):
        """Stage 2 prefetch mode: draft passage k+1 on API lane while passage k renders on GPU/CPU."""
        key = (novel_id, chapter)
        sched = self.passage_jobs._get_scheduler()
        run_tag = uuid4().hex[:8]
        draft_errors = []
        scheduled_passages = set()
        pending_indices = [idx for idx in range(1, total + 1) if not self.chapters.video_path(novel_id, chapter, idx).is_file()]

        if not pending_indices:
            return []

        prev_sb_tid = None
        for idx in pending_indices:
            p_key = (novel_id, chapter, idx)
            sb_tid = f'{novel_id}:ch{chapter}:p{idx}:sb:{run_tag}'

            def _do_storyboard(_t, pk=p_key, i=idx):
                self._update(key, currentPassage=i, message=f'第 {i}/{total} 段：API 通道预取分镜中…')
                draft = self.chapters.draft(*pk, 'get')
                if not draft or not draft.get('shots'):
                    draft = self.chapters.draft(*pk, 'generate')
                if not draft.get('reviewed'):
                    draft = self.chapters.draft(*pk, 'review', edits=draft['shots'])
                return draft

            def _after_storyboard(_t, _draft, pk=p_key, i=idx):
                if not self.chapters.video_path(*pk).is_file():
                    existing_status = self.passage_jobs.status(pk)
                    if existing_status['status'] not in ACTIVE:
                        self.passage_jobs.schedule(
                            pk, retry=(existing_status['status'] == 'failed'),
                            voice=voice, inner_voice=inner_voice,
                        )
                with self.lock:
                    scheduled_passages.add(i)

            def _on_sb_fail(_t, exc, i=idx):
                with self.lock:
                    draft_errors.append((i, exc))
                    scheduled_passages.add(i)

            sched.submit(
                Task(
                    id=sb_tid, kind='storyboard', lane=Lane.API,
                    priority=(chapter, idx, 0, -5),
                    deps=[prev_sb_tid] if prev_sb_tid else [],
                    payload={'novelId': novel_id, 'chapter': chapter, 'passage': idx},
                ),
                fn=_do_storyboard,
                on_done=_after_storyboard,
                on_fail=_on_sb_fail,
            )
            prev_sb_tid = sb_tid

        # Wait via scheduler Condition until all passages reach terminal states
        def _chapter_settled(_s):
            with self.lock:
                if draft_errors:
                    return True
                if len(scheduled_passages) < len(pending_indices):
                    return False
            done_count = 0
            for idx in pending_indices:
                p_key = (novel_id, chapter, idx)
                if self.chapters.video_path(*p_key).is_file():
                    done_count += 1
                    continue
                st = self.passage_jobs.status(p_key)
                if st['status'] in ('ready', 'needs_human_review', 'failed'):
                    done_count += 1
                    continue
                return False
            return done_count == len(pending_indices)

        while not sched.wait(_chapter_settled, timeout=1.0):
            completed_p = sum(1 for i in range(1, total + 1) if self.chapters.video_path(novel_id, chapter, i).is_file())
            self._update(
                key,
                completedPassages=completed_p,
                message=f'全章并行流水线运行中（已完成 {completed_p}/{total} 段）…',
            )

        if draft_errors:
            idx, exc = draft_errors[0]
            raise ChapterError(f'第 {idx} 段分镜生成失败：{exc}')

        hitl_indices = []
        for idx in pending_indices:
            p_key = (novel_id, chapter, idx)
            if self.chapters.video_path(*p_key).is_file():
                continue
            st = self.passage_jobs.status(p_key)
            if st['status'] == 'needs_human_review':
                hitl_indices.append(idx)
            elif st['status'] == 'failed':
                raise ChapterError(f'第 {idx} 段生成失败：{st.get("message") or "未知错误"}')
        return hitl_indices

    def _run(self, novel_id, chapter, voice=None, inner_voice=None):
        key = (novel_id, chapter)
        try:
            detail = self.chapters.detail(novel_id, chapter)
            total = detail['passageCount']
            if _scheduler_enabled() and self.passage_jobs is not None:
                hitl_indices = self._run_scheduled(novel_id, chapter, total, voice=voice, inner_voice=inner_voice)
                if hitl_indices:
                    first_hitl = hitl_indices[0]
                    hitl_str = '、'.join(f'第{i}段' for i in hitl_indices)
                    self._update(
                        key, status='needs_human_review', currentPassage=first_hitl,
                        message=f'{hitl_str}触发 Human-in-the-Loop 挂起（其余段落已并行完成），请前往单镜返工台确认放行。',
                        reworkUrl=f'/novels/{novel_id}/clips/p{chapter}-{first_hitl}',
                    )
                    return
            else:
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
                    self._update(key, currentPassage=idx, message=f'第 {idx}/{total} 段：检查并自动补齐固定场景与角色底图…')
                    self.passage_jobs.ensure_v5_assets(
                        novel_id,
                        draft,
                        status_cb=lambda msg, i=idx: self._update(key, currentPassage=i, message=f'第 {i}/{total} 段：{msg}'),
                    )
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
                        if st['status'] == 'needs_human_review':
                            self._update(
                                key, status='needs_human_review', currentPassage=idx,
                                message=f'第 {idx}/{total} 段触发 Human-in-the-Loop 挂起：{st.get("message") or "请前往单镜返工台确认放行"}',
                                reworkUrl=f'/novels/{novel_id}/clips/p{chapter}-{idx}',
                            )
                            return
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