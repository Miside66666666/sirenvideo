"""Local API for editing, regenerating, and approving individual shots."""
import argparse
import json
import math
import mimetypes
import os
import re
import secrets
import shutil
import traceback
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from threading import RLock
from urllib.parse import parse_qs, quote, unquote, urlsplit
from uuid import uuid4

import mastering
import media
import storage
from chapters import ChapterError, MAX_VIDEO_BYTES
from characters import CHAR_ID_PATTERN, CharacterError, MAX_IMAGE_BYTES
from gpu_cluster import ComfyPool
from lipsync_engine import LipSyncEngine
from passage_video import ChapterAutomator, PassageJobs, assemble_chapter, maybe_assemble_chapter
from pipeline_scheduler import Lane, PipelineScheduler, Task
from resource_monitor import ResourceMonitor
from rework_studio import ACTIVE, ApiError, PassageClipStudio, render_local, shot_name, validate_edit
from speech_engine import SpeechEngine
from storyboard import StoryboardAgent
from catalog import Catalog, CatalogError, DEMO_CLIP, DEMO_NOVEL, ID_PATTERN, MAX_SOURCE_BYTES

ROOT = Path(__file__).resolve().parent
DIST = ROOT.parent / 'frontend' / 'dist'
ROLES = {
    'taylor': '泰勒，银灰短发、深灰西装的六十岁美国官员。',
    'lin_feng': '林枫，黑发、金丝眼镜、深色西装的东亚男性。',
    'neumann': '冯·诺依曼，苍白瘦削、穿旧西装并戴深色礼帽。',
}
ANCHORS = {
    'cut': '独立起镜', 'previous': '上一镜尾帧', 'lin_feng': '林枫参考图',
    'neumann': '冯·诺依曼参考图', 'taylor': '泰勒参考图',
}


VOICE_OPTIONS = [
    {'id': 'yunjian', 'label': '云健（故事旁白男声）'},
    {'id': 'yunxi', 'label': '云希（青年主角男声）'},
    {'id': 'yunyang', 'label': '云扬（沉稳新闻男声）'},
    {'id': 'xiaoxiao', 'label': '晓晓（温暖女声）'},
]


def _pick_voice(raw, default_id):
    if raw is None or raw == '':
        return default_id
    if not isinstance(raw, str) or raw not in media.NARRATOR_VOICES:
        raise ApiError('不支持所选音色。')
    return raw


class Studio:
    def __init__(self, sample, data, comfy_url):
        self.sample = sample
        self.data = data
        self.comfy_url = comfy_url
        data.mkdir(parents=True, exist_ok=True)
        self.lock = RLock()
        self.worker = ThreadPoolExecutor(max_workers=1)
        self.shots = json.loads((sample / 'plan.json').read_text(encoding='utf-8'))
        self.captions = json.loads((sample / 'captions.json').read_text(encoding='utf-8'))
        self.state_path = data / 'state.json'
        self.state = (json.loads(self.state_path.read_text(encoding='utf-8')) if self.state_path.exists()
                      else {'jobs': {}, 'approved': {}})
        for job in self.state['jobs'].values():
            if job['status'] in ACTIVE:
                job.update(status='failed', message='本地服务曾中断。继续原任务可恢复已提交的云端任务。')
        self.save()

    def save(self):
        pending = self.state_path.with_suffix('.tmp')
        pending.write_text(json.dumps(self.state, ensure_ascii=False, indent=2), encoding='utf-8')
        pending.replace(self.state_path)

    def shot(self, index):
        if not 1 <= index <= len(self.shots):
            raise ApiError('找不到这个镜头。', 404)
        return self.shots[index - 1]

    def job(self, index, job_id):
        job = self.state['jobs'].get(job_id)
        if not job or job['shot'] != index:
            raise ApiError('找不到这个版本。', 404)
        return job

    def original(self, index):
        return self.sample / f'{shot_name(index)}.mp4'

    def raw(self, index, job_id):
        return self.original(index) if not job_id else self.data / job_id / 'source.mp4'

    def public_job(self, job):
        result = dict(job)
        result['provider'] = bool(job['provider'])
        result['video'] = f"/media/versions/{job['id']}.mp4" if job['status'] == 'ready' else None
        return result

    def overview(self):
        with self.lock:
            shots = []
            for index, shot in enumerate(self.shots, 1):
                approved = self.state['approved'].get(str(index))
                cases = [self.public_job(job) for job in reversed(self.state['jobs'].values())
                         if job['shot'] == index]
                current = next((job for job in cases if job['id'] == approved), None)
                anchor_from = self.state['approved'].get(str(index - 1)) if shot['anchor'] == 'previous' else None
                anchor_picture = self.state['jobs'].get(anchor_from, {}).get('pictureVersion')
                needs_review = shot['anchor'] == 'previous' and anchor_picture != (current or {}).get('anchorVersion')
                shots.append({
                    **shot, 'id': index, 'duration': 5, 'anchorLabel': ANCHORS[shot['anchor']],
                    'poster': f'/media/sample/{shot_name(index)}.jpg',
                    'original': f'/media/sample/{shot_name(index)}.mp4',
                    'captions': [cue for cue in self.captions if cue['shot'] == index],
                    'approved': approved, 'needsReview': needs_review, 'versions': cases,
                })
            return {'shots': shots, 'mode': 'comfy' if self.comfy_url else 'demo'}

    def schedule(self, index, data):
        self.shot(index)
        edit = validate_edit(data, max_duration=5)
        with self.lock:
            if any(job['shot'] == index and job['status'] in ACTIVE for job in self.state['jobs'].values()):
                raise ApiError('这个镜头已经有任务在处理。', 409)
            if any(job['shot'] == index and job.get('pendingSubmission') and job['status'] == 'failed'
                   for job in self.state['jobs'].values()) and edit['kind'] == 'video' and self.comfy_url:
                raise ApiError('上一条云端提交仍待确认，请先继续原任务。', 409)
            previous = (self.state['approved'].get(str(index - 1))
                        if self.shot(index)['anchor'] == 'previous' else None)
            # Track the actual picture source rather than audio/subtitle-only versions.
            if previous:
                previous = self.state['jobs'][previous]['pictureVersion']
            base = self.state['approved'].get(str(index))
            base_job = self.state['jobs'].get(base, {})
            job_id = uuid4().hex
            ai = edit['kind'] == 'video' and bool(self.comfy_url)
            picture_version = job_id if edit['kind'] == 'video' else base_job.get('pictureVersion')
            job = {
                **edit, 'id': job_id, 'shot': index, 'base': base, 'provider': self.comfy_url if ai else None,
                'number': 2 + sum(other['shot'] == index for other in self.state['jobs'].values()),
                'created': datetime.now(timezone.utc).isoformat(), 'seed': secrets.randbits(64),
                'anchorVersion': previous if edit['kind'] == 'video' else base_job.get('anchorVersion'),
                'pictureVersion': picture_version, 'attempt': 1,
                'status': 'queued', 'progress': 0, 'message': '已加入队列。',
            }
            self.state['jobs'][job_id] = job
            self.save()
            self.worker.submit(self.process, job_id)
            return self.public_job(job)

    def update(self, job_id, **changes):
        with self.lock:
            self.state['jobs'][job_id].update(changes)
            self.save()

    def process(self, job_id):
        with self.lock:
            job = dict(self.state['jobs'][job_id])
        directory = self.data / job_id
        source = directory / 'source.mp4'
        output = directory / 'preview.mp4'
        try:
            directory.mkdir(exist_ok=True)
            self.update(job_id, status='running', progress=12, message='正在准备镜头素材。')
            if not source.exists():
                if job['provider']:
                    self.generate(job, source)
                else:
                    original = self.raw(job['shot'], job['base'])
                    if job['kind'] == 'patch':
                        media.repair_frames_blend(original, source, job.get('patchStart', 0), job.get('patchEnd', 1), 5)
                    elif job['kind'] == 'video':
                        render_local(original, source, [], False, zoom=True, duration=5)
                    else:
                        pending = source.with_suffix('.part.mp4')
                        shutil.copyfile(original, pending)
                        pending.replace(source)
            self.update(job_id, progress=78, message='正在导出候选预览。')
            captions = [] if job['provider'] else job['captions']
            render_local(source, output, captions, job['audio'] == 'mute', duration=5)
            self.update(job_id, status='ready', progress=100, message='候选版本可预览。')
        except Exception as error:
            self.update(job_id, status='failed', message=str(error)[:800] or '任务处理失败。')

    def generate(self, job, source):
        job_id, index, base = job['id'], job['shot'], job['provider']
        template = json.loads((self.sample / 'workflow.json').read_text(encoding='utf-8'))
        roles = media.workflow_roles(template)
        prompt_id = job.get('promptId')
        client_id = f'rework-{job_id}-{job["attempt"]}'
        if not prompt_id and job.get('pendingSubmission'):
            prompt_id = media.recover_task(base, client_id)
            if not prompt_id:
                raise RuntimeError('云端暂未查到该提交，请核对原云机后再继续原任务。')
            self.update(job_id, promptId=prompt_id, pendingSubmission=False)
        if not prompt_id:
            stat = media.request_json(base + '/system_stats', timeout=4)
            if not isinstance(stat, dict) or 'system' not in stat:
                raise ValueError('该地址没有返回 ComfyUI 系统信息。')
            shot = self.shot(index)
            anchor = shot['anchor']
            frame = None
            if anchor == 'previous':
                frame = source.parent / f'rework_{job_id}_start.png'
                media.extract_frame(self.raw(index - 1, job['anchorVersion']), frame, shot_seconds=5)
            elif anchor != 'cut':
                reference = self.sample / f'{anchor}_scene.png'
                if not reference.is_file():
                    reference = self.sample / f'{anchor}_ref.png'
                frame = source.parent / f'rework_{job_id}_ref.png'
                shutil.copyfile(reference, frame)
            uploaded = media.upload_frame(base, frame) if frame else None
            voice = f'用清晰普通话说：「{shot["dialogue"]}」。' if shot['dialogue'] else '全程无对白、无旁白、无人声。'
            direction = '保留独立的画外音，角色嘴唇不动。' if index == 8 else ''
            if job['audio'] == 'mute' or not shot['dialogue']:
                voice = '全程无对白、无旁白、无人声。'
                direction = ''
            role = ROLES.get(shot['role'], '')
            prompt = f'写实电影风，5 秒镜头。{role}{job["prompt"]} {voice}{direction} 画面无文字、标识和字幕。'
            workflow = media.make_workflow(template, roles, {'prompt': prompt, 'name': shot_name(index)},
                                           uploaded, job_id, job['seed'], duration=5)
            self.update(job_id, pendingSubmission=True)
            try:
                result = media.request_json(base + '/prompt', {'prompt': workflow, 'client_id': client_id})
            except RuntimeError as error:
                if isinstance(error.__cause__, media.HTTPError) and 400 <= error.__cause__.code < 500:
                    self.update(job_id, pendingSubmission=False)
                raise
            prompt_id = result.get('prompt_id')
            if not prompt_id:
                raise RuntimeError('云端未返回任务 ID，请继续原任务查询是否已提交。')
            self.update(job_id, promptId=prompt_id, pendingSubmission=False)
        self.update(job_id, progress=35, message='云端排队或生成中。')
        try:
            item = media.wait_for_mp4(base, prompt_id, roles['save'], 900)
        except media.ComfyGenerationError:
            self.update(job_id, promptId=None, attempt=job['attempt'] + 1)
            raise
        self.update(job_id, progress=65, message='正在下载云端结果。')
        media.download_mp4(base, item, source)

    def retry(self, index, job_id):
        if not isinstance(job_id, str):
            raise ApiError('版本 ID 无效。')
        with self.lock:
            job = self.job(index, job_id)
            if job['status'] != 'failed':
                raise ApiError('只有失败的任务可以继续。', 409)
            if any(other['shot'] == index and other['status'] in ACTIVE for other in self.state['jobs'].values()):
                raise ApiError('这个镜头已有任务在处理。', 409)
            self.update(job_id, status='queued', progress=0, message='已重新加入队列。')
            self.worker.submit(self.process, job_id)
            return self.public_job(job)

    def approve(self, index, job_id, expected):
        with self.lock:
            current = self.state['approved'].get(str(index))
            if current != expected:
                raise ApiError('当前版本已变化。请刷新后重新比较。', 409)
            if job_id and self.job(index, job_id)['status'] != 'ready':
                raise ApiError('这个版本还不能采用。', 409)
            self.state['approved'][str(index)] = job_id
            self.save()

    def media_path(self, url):
        sample = re.fullmatch(r'/media/sample/(shot_\d{3}\.(?:mp4|jpg))', url)
        if sample:
            return self.sample / sample[1]
        version = re.fullmatch(r'/media/versions/([a-f0-9]{32})\.mp4', url)
        if version:
            with self.lock:
                job = self.state['jobs'].get(version[1])
                if job and job['status'] == 'ready':
                    return self.data / version[1] / 'preview.mp4'
        raise ApiError('找不到媒体文件。', 404)


class Handler(BaseHTTPRequestHandler):
    def json_response(self, value, status=200):
        payload = json.dumps(value, ensure_ascii=False).encode('utf-8')
        self.send_response(status)
        self.send_header('Content-Type', 'application/json; charset=utf-8')
        self.send_header('Content-Length', str(len(payload)))
        self.send_header('Cache-Control', 'no-store')
        self.end_headers()
        if self.command != 'HEAD':
            self.wfile.write(payload)

    def body(self):
        size = self.headers.get('Content-Length', '')
        if self.headers.get_content_type() != 'application/json' or not size.isdecimal() or not 0 < int(size) <= 65536:
            raise ApiError('请求需要有效的 JSON 数据。')
        try:
            body = json.loads(self.rfile.read(int(size)))
        except (UnicodeError, ValueError) as error:
            raise ApiError('JSON 格式有误。') from error
        if not isinstance(body, dict):
            raise ApiError('请求数据需要是 JSON 对象。')
        return body

    def serve_file(self, path, attachment=None):
        if not path.is_file():
            raise ApiError('找不到文件。请先编译前端。', 404)
        size = path.stat().st_size
        start, end, partial = 0, size - 1, self.headers.get('Range')
        if partial:
            match = re.fullmatch(r'bytes=(\d*)-(\d*)', partial)
            if match and match[1]:
                start = int(match[1])
                end = min(end, int(match[2])) if match[2] else end
            elif match and match[2]:
                start = max(0, size - int(match[2]))
            else:
                start = size
            if start > end:
                self.send_response(416)
                self.send_header('Content-Range', f'bytes */{size}')
                self.end_headers()
                return
        length = end - start + 1
        self.send_response(206 if partial else 200)
        self.send_header('Content-Type', mimetypes.guess_type(path.name)[0] or 'application/octet-stream')
        self.send_header('Content-Length', str(length))
        self.send_header('Accept-Ranges', 'bytes')
        self.send_header('X-Content-Type-Options', 'nosniff')
        if attachment:
            self.send_header('Content-Disposition', "attachment; filename*=UTF-8''" + quote(attachment, safe=''))
        if partial:
            self.send_header('Content-Range', f'bytes {start}-{end}/{size}')
        self.end_headers()
        if self.command == 'HEAD':
            return
        with path.open('rb') as stream:
            stream.seek(start)
            while length:
                chunk = stream.read(min(length, 256 * 1024))
                if not chunk:
                    break
                self.wfile.write(chunk)
                length -= len(chunk)

    def route(self):
        studio, catalog = self.server.studio, self.server.catalog
        path = urlsplit(self.path).path
        if path == '/api/novels':
            if self.command in ('GET', 'HEAD'):
                self.json_response({
                    'novels': catalog.list_novels(),
                    'mode': 'comfy' if studio.comfy_url else 'demo',
                    'storyModel': catalog.chapters.agent.model if catalog.chapters.agent else None,
                })
            else:
                size = self.headers.get('Content-Length', '')
                if self.headers.get_content_type() != 'application/octet-stream' or not re.fullmatch(r'\d{1,9}', size):
                    raise ApiError('请上传一个原稿文件。')
                if not 0 < int(size) <= MAX_SOURCE_BYTES:
                    raise ApiError('请上传 25 MB 以内的非空文件。', 413)
                try:
                    novel = catalog.add_novel(unquote(self.headers.get('X-File-Name', '')),
                                              unquote(self.headers.get('X-Novel-Title', '')), int(size), self.rfile)
                except CatalogError as error:
                    raise ApiError(str(error)) from error
                catalog.chapters.prepare(novel['id'])
                self.json_response(novel, 201)
            return

        chapter_route = re.fullmatch(
            rf'/api/novels/({ID_PATTERN})/chapters(?:/([0-9]{{1,6}})(?:/(video|automate)|/passages/([0-9]{{1,6}})/(draft|video|generation))?)?', path)
        if chapter_route:
            novel_id, chapter, chapter_op, passage, resource = chapter_route.groups()
            if catalog.novel(novel_id) is None:
                raise ApiError('找不到该小说。', 404)
            chapters = catalog.chapters
            if not chapter:
                if not catalog.get_source(novel_id):
                    self.json_response({'status': 'missing', 'message': '这本小说还没有可读的原稿。', 'chapters': []})
                    return
                if self.command == 'POST':
                    self.body()
                chapters.prepare(novel_id, retry=self.command == 'POST')
                result = {
                    **chapters.listing(novel_id),
                    'agentAvailable': bool(chapters.agent),
                    'storyModel': chapters.agent.model if chapters.agent else None,
                    'voices': VOICE_OPTIONS,
                    'defaultVoice': media.DEFAULT_NARRATOR_VOICE,
                    'defaultInnerVoice': media.DEFAULT_INNER_VOICE,
                }
            elif chapter_op == 'automate':
                number = int(chapter)
                automator = self.server.chapter_automator
                if self.command == 'POST':
                    body = self.body()
                    voice = _pick_voice(body.get('voice'), media.DEFAULT_NARRATOR_VOICE)
                    inner_voice = _pick_voice(body.get('innerVoice'), media.DEFAULT_INNER_VOICE)
                    try:
                        self.json_response(automator.start(novel_id, number, voice=voice, inner_voice=inner_voice), 202)
                    except ChapterError as error:
                        raise ApiError(str(error)) from error
                else:
                    if chapters.detail(novel_id, number) is None:
                        raise ApiError('找不到该章节。', 404)
                    self.json_response(automator.status(novel_id, number))
                return
            elif chapter_op == 'video':
                number = int(chapter)
                detail = chapters.detail(novel_id, number)
                if detail is None:
                    raise ApiError('找不到该章节。', 404)
                target = chapters.chapter_video_path(novel_id, number)
                if self.command == 'POST':
                    if detail['completedCount'] < detail['passageCount'] or not detail['passageCount']:
                        raise ApiError(f'请先完成本章全部 {detail["passageCount"]} 个片段的视频生成（当前已完成 {detail["completedCount"]} 个）。')
                    sources = [chapters.video_path(novel_id, number, i) for i in range(1, detail['passageCount'] + 1)]
                    assemble_chapter(sources, target)
                    self.json_response({'chapterVideoUrl': chapters.chapter_video_url(novel_id, number)})
                else:
                    if not target.is_file():
                        raise ApiError('本章还未合成完整视频。', 404)
                    self.serve_file(target)
                return
            elif not passage and self.command in ('GET', 'HEAD'):
                result = chapters.detail(novel_id, int(chapter))
            elif resource == 'generation':
                key = novel_id, int(chapter), int(passage)
                detail = chapters.detail(novel_id, key[1])
                if not detail or not 1 <= key[2] <= detail['passageCount']:
                    raise ApiError('找不到该章节或片段。', 404)
                jobs = self.server.passage_jobs
                if self.command == 'POST':
                    body = self.body()
                    action = body.get('action')
                    if action not in ('start', 'retry'):
                        raise ApiError('请选择生成成片或继续前一次任务。')
                    voice = _pick_voice(body.get('voice'), media.DEFAULT_NARRATOR_VOICE)
                    inner_voice = _pick_voice(body.get('innerVoice'), media.DEFAULT_INNER_VOICE)
                    try:
                        self.json_response(
                            jobs.schedule(key, retry=action == 'retry', voice=voice, inner_voice=inner_voice), 202,
                        )
                    except ChapterError as error:
                        raise ApiError(str(error)) from error
                    return
                result = jobs.status(key)
            elif resource == 'video':
                number, index = int(chapter), int(passage)
                if self.command == 'POST':
                    size = self.headers.get('Content-Length', '')
                    if self.headers.get_content_type() != 'application/octet-stream' or not re.fullmatch(r'[0-9]{1,9}', size):
                        raise ApiError('请选择要关联的 MP4 成片。')
                    if not 0 < int(size) <= MAX_VIDEO_BYTES:
                        raise ApiError('请上传 256 MB 以内的非空 MP4 成片。', 413)
                    try:
                        result = chapters.save_video(novel_id, number, index, int(size), self.rfile)
                    except ChapterError as error:
                        raise ApiError(str(error)) from error
                    if result is None:
                        raise ApiError('找不到该章节或片段。', 404)
                    result['chapterMerged'] = maybe_assemble_chapter(chapters, novel_id, number)
                    self.json_response(result, 201)
                elif self.command == 'DELETE':
                    result = chapters.delete_video(novel_id, number, index)
                    if result is None:
                        raise ApiError('找不到该章节或片段。', 404)
                    self.json_response(result)
                else:
                    video = chapters.video_path(novel_id, number, index)
                    if not video.is_file():
                        raise ApiError('这个片段还没有成片。', 404)
                    self.serve_file(video)
                return
            elif resource == 'draft':
                if self.command == 'POST':
                    body = self.body()
                    operation = body.get('action')
                    if operation not in ('generate', 'regenerate', 'review'):
                        raise ApiError('请选择生成、重新生成或保存审核。')
                else:
                    body, operation = {}, 'get'
                try:
                    result = chapters.draft(novel_id, int(chapter), int(passage), operation, body.get('shots'))
                except ChapterError as error:
                    raise ApiError(str(error)) from error
            else:
                raise ApiError('该章节不支持此操作。', 405)
            if result is None:
                raise ApiError('找不到该章节或片段。', 404)
            self.json_response(result)
            return

        qa_passage = re.fullmatch(
            rf'/api/novels/({ID_PATTERN})/chapters/([0-9]{{1,6}})/passages/([0-9]{{1,6}})/qa(?:/(run|approve))?', path)
        if qa_passage:
            novel_id, chap_s, pass_s, qa_act = qa_passage.groups()
            key = (novel_id, int(chap_s), int(pass_s))
            if self.command in ('GET', 'HEAD'):
                rep = self.server.passage_jobs.read_qa_report(key)
                self.json_response(rep or {
                    'novelId': novel_id, 'chapter': int(chap_s), 'passage': int(pass_s),
                    'clipId': f'p{chap_s}-{pass_s}', 'status': 'unchecked', 'shots': [],
                })
            elif self.command == 'POST':
                body = self.body() if int(self.headers.get('Content-Length') or '0') > 0 else {}
                action = qa_act or body.get('action') or 'run'
                try:
                    if action == 'approve':
                        res = self.server.passage_jobs.approve_hitl(key, note=body.get('note', ''))
                    else:
                        res = self.server.passage_jobs.inspect_passage_shots(
                            key, shot_index=body.get('shotIndex'), run_attribution=True,
                        )
                except ChapterError as error:
                    raise ApiError(str(error)) from error
                self.json_response(res)
            else:
                raise ApiError('不支持此请求方式。', 405)
            return

        if path == '/api/storage/sync':
            if self.command != 'POST':
                raise ApiError('请使用 POST 触发对象存储同步。', 405)
            store = storage.default_store()
            sync_res = store.sync_local_data(self.server.catalog.root)
            self.json_response({**sync_res, 'stats': store.stats(force=True)})
            return

        if path == '/api/qa/run-all':
            if self.command != 'POST':
                raise ApiError('请使用 POST 触发批量质检。', 405)
            body = self.body() if int(self.headers.get('Content-Length') or '0') > 0 else {}
            target_novel = body.get('novelId')
            novels_to_scan = [catalog.novel(target_novel)] if target_novel else catalog.list_novels()
            inspected = []
            for bk in novels_to_scan:
                if not bk:
                    continue
                for cl in (bk.get('clips') or []):
                    parsed = self.server.passage_studio.parse_clip_id(cl.get('id', ''))
                    if not parsed:
                        continue
                    try:
                        rep = self.server.passage_jobs.inspect_passage_shots((bk['id'], parsed[0], parsed[1]))
                        inspected.append(rep['clipId'])
                    except ChapterError:
                        continue
            self.json_response({**self.server.passage_jobs.qa_summary(target_novel), 'inspectedClips': inspected})
            return

        if path == '/api/v6/status' and self.command in ('GET', 'HEAD'):
            self.json_response({
                'speech': self.server.speech_engine.health(),
                'lipsync': self.server.lipsync_engine.health(),
                'mastering': {'enabled': True, 'targetLufs': -16.0, 'bgmDucking': True, 'tightCut': True},
            })
            return

        tasks_route = re.fullmatch(rf'/api/novels/({ID_PATTERN})/tasks', path)
        if tasks_route and self.command in ('GET', 'HEAD'):
            novel_id = tasks_route[1]
            if catalog.novel(novel_id) is None:
                raise ApiError('找不到该小说。', 404)
            self.json_response({'tasks': catalog.chapters.list_tasks(novel_id)})
            return

        ep_route = re.fullmatch(rf'/api/novels/({ID_PATTERN})/episodes(?:/([a-zA-Z0-9_-]+)(?:/(video))?)?', path)
        if ep_route:
            novel_id, ep_id, ep_op = ep_route.groups()
            book = catalog.novel(novel_id)
            if book is None:
                raise ApiError('找不到该小说。', 404)
            ep_dir = catalog.chapters.novel_directory(novel_id) / 'episodes'
            ep_dir.mkdir(parents=True, exist_ok=True)
            ep_store = getattr(self.server, 'episode_jobs', None)
            if ep_store is None:
                ep_store = {}
                self.server.episode_jobs = ep_store
            ep_lock = getattr(self.server, 'episode_lock', None)
            if ep_lock is None:
                ep_lock = RLock()
                self.server.episode_lock = ep_lock

            if ep_id and ep_op == 'video' and self.command in ('GET', 'HEAD'):
                mp4 = ep_dir / f'{ep_id}.mp4'
                if not mp4.is_file():
                    raise ApiError('剧场版合集尚未生成或文件不存在。', 404)
                self.serve_file(mp4)
                return

            if not ep_id and self.command in ('GET', 'HEAD'):
                with ep_lock:
                    jobs_list = [dict(v) for v in ep_store.values() if v.get('novelId') == novel_id]
                known_ids = {j['id'] for j in jobs_list}
                for mp4 in sorted(ep_dir.glob('*.mp4'), key=lambda p: p.stat().st_mtime, reverse=True):
                    eid = mp4.stem
                    if eid not in known_ids:
                        jobs_list.append({
                            'id': eid,
                            'novelId': novel_id,
                            'title': eid,
                            'status': 'ready',
                            'videoUrl': f'/api/novels/{novel_id}/episodes/{eid}/video',
                            'sizeMB': round(mp4.stat().st_size / (1024 * 1024), 2),
                        })
                self.json_response({'episodes': jobs_list})
                return

            if not ep_id and self.command == 'POST':
                body = self.body()
                raw_chapters = body.get('chapters')
                if not isinstance(raw_chapters, list) or not raw_chapters:
                    raise ApiError('请提供非空章节号列表 chapters，例如 [4, 5, 6]。')
                chap_nums = [int(c) for c in raw_chapters]
                title = str(body.get('title') or f'E_{chap_nums[0]}_{chap_nums[-1]}').strip()[:40]
                safe_title = re.sub(r'[^a-zA-Z0-9_-]+', '_', title).strip('_') or 'episode'
                include_cards = bool(body.get('includeTitleCards', True))

                entries = []
                for ch_num in chap_nums:
                    mp4 = catalog.chapters.chapter_video_path(novel_id, ch_num)
                    if not mp4.is_file():
                        raise ApiError(f'第 {ch_num} 章尚未生成完整章节视频，请先完成该章合片。', 400)
                    detail = catalog.chapters.detail(novel_id, ch_num) or {}
                    entries.append({
                        'path': mp4,
                        'label': f'第 {ch_num} 章',
                        'title': detail.get('title') or f'第{ch_num}章',
                    })

                eid = f'{safe_title}_{uuid4().hex[:6]}'
                out_mp4 = ep_dir / f'{eid}.mp4'
                record = {
                    'id': eid,
                    'novelId': novel_id,
                    'title': title,
                    'chapters': chap_nums,
                    'status': 'queued',
                    'message': f'已提交 CPU 通道合成剧场版合集（第 {chap_nums[0]}–{chap_nums[-1]} 章）…',
                    'videoUrl': None,
                    'createdAt': datetime.now(timezone.utc).isoformat(),
                }
                with ep_lock:
                    ep_store[eid] = record

                def _run_merge(_t):
                    with ep_lock:
                        ep_store[eid].update(status='running', message='正在执行多章剧场版无缝合并与片头卡渲染…')
                    res = mastering.merge_chapters_to_episode(entries, out_mp4, include_title_cards=include_cards)
                    with ep_lock:
                        ep_store[eid].update(
                            status='ready',
                            message='剧场版合集已导出完成。',
                            videoUrl=f'/api/novels/{novel_id}/episodes/{eid}/video',
                            telemetry=res,
                            sizeMB=res.get('sizeMB'),
                        )
                    return res

                def _on_merge_fail(_t, exc):
                    with ep_lock:
                        ep_store[eid].update(status='failed', message=f'合集导出失败：{str(exc)[:200]}')

                self.server.scheduler.submit(
                    Task(
                        id=f'episode:{novel_id}:{eid}',
                        kind='master',
                        lane=Lane.CPU,
                        priority=(999, 0, 0, 0),
                        payload={'novelId': novel_id, 'episodeId': eid, 'chapters': chap_nums},
                    ),
                    fn=_run_merge,
                    on_fail=_on_merge_fail,
                )
                self.json_response(record, 202)
                return

            if ep_id and not ep_op and self.command in ('GET', 'HEAD'):
                with ep_lock:
                    rec = ep_store.get(ep_id)
                if rec is None:
                    mp4 = ep_dir / f'{ep_id}.mp4'
                    if mp4.is_file():
                        rec = {
                            'id': ep_id, 'novelId': novel_id, 'title': ep_id,
                            'status': 'ready', 'videoUrl': f'/api/novels/{novel_id}/episodes/{ep_id}/video',
                            'sizeMB': round(mp4.stat().st_size / (1024 * 1024), 2),
                        }
                    else:
                        raise ApiError('找不到该剧场版合集任务。', 404)
                self.json_response(rec)
                return
            raise ApiError('不支持此请求方式。', 405)

        char_route = re.fullmatch(
            rf'/api/novels/({ID_PATTERN})/characters(?:/({CHAR_ID_PATTERN})(?:/(image))?)?', path)
        if char_route:
            novel_id, char_id, image_op = char_route.groups()
            if catalog.novel(novel_id) is None:
                raise ApiError('找不到该小说。', 404)
            characters = catalog.characters
            if not char_id:
                if self.command in ('GET', 'HEAD'):
                    self.json_response({'characters': characters.list_for(novel_id)})
                elif self.command == 'POST':
                    body = self.body()
                    try:
                        created = characters.create(novel_id, body.get('name'), body.get('appearance'))
                    except CharacterError as error:
                        raise ApiError(str(error)) from error
                    self.json_response(created, 201)
                else:
                    raise ApiError('不支持此请求方式。', 405)
                return
            if image_op == 'image':
                if self.command in ('GET', 'HEAD'):
                    image = characters.image_path(novel_id, char_id)
                    if not image:
                        raise ApiError('该角色还没有参考图。', 404)
                    self.serve_file(image)
                elif self.command == 'POST':
                    size = self.headers.get('Content-Length', '')
                    if self.headers.get_content_type() != 'application/octet-stream' or not re.fullmatch(r'\d{1,9}', size):
                        raise ApiError('请上传一张参考图。')
                    if not 0 < int(size) <= MAX_IMAGE_BYTES:
                        raise ApiError('请上传 10 MB 以内的非空参考图。', 413)
                    try:
                        updated = characters.save_image(
                            novel_id, char_id, unquote(self.headers.get('X-File-Name', '')), int(size), self.rfile,
                        )
                    except CharacterError as error:
                        raise ApiError(str(error)) from error
                    if updated is None:
                        raise ApiError('找不到该角色。', 404)
                    self.json_response(updated)
                else:
                    raise ApiError('不支持此请求方式。', 405)
                return
            if self.command == 'DELETE':
                if not characters.delete(novel_id, char_id):
                    raise ApiError('找不到该角色。', 404)
                self.json_response({'ok': True})
            elif self.command == 'POST':
                body = self.body()
                try:
                    updated = characters.update(novel_id, char_id, body.get('name'), body.get('appearance'))
                except CharacterError as error:
                    raise ApiError(str(error)) from error
                if updated is None:
                    raise ApiError('找不到该角色。', 404)
                self.json_response(updated)
            else:
                raise ApiError('不支持此请求方式。', 405)
            return

        clip_root = f'/api/novels/{DEMO_NOVEL}/clips/{DEMO_CLIP}'
        if self.command in ('GET', 'HEAD'):
            novel = re.fullmatch(rf'/api/novels/({ID_PATTERN})(/source)?', path)
            if novel:
                record = catalog.get_source(novel[1]) if novel[2] else catalog.novel(novel[1])
                if record is None:
                    raise ApiError('找不到该原稿或小说。', 404)
                if novel[2]:
                    self.serve_file(record[0], attachment=record[1])
                else:
                    self.json_response(record)
            elif path == '/api/overview':
                novels_list = catalog.list_novels()
                total_chapters = sum(int(n.get('chapterCount') or 0) for n in novels_list)
                total_chars = 0
                total_scenes = 0
                total_voices = 0
                ready_chapters = 0
                ready_passages = 0
                all_scenes = []
                all_voices = []
                for item in novels_list:
                    nid = item['id']
                    a_sum = catalog.chapters.assets_summary(nid)
                    total_chars += a_sum['characterCount']
                    total_scenes += a_sum['sceneCount']
                    total_voices += a_sum['voiceRefCount']
                    for sc in a_sum['scenes']:
                        all_scenes.append({**sc, 'novelId': nid, 'novelTitle': item['title']})
                    for vc in a_sum['voices']:
                        all_voices.append({**vc, 'novelId': nid, 'novelTitle': item['title']})
                    v_info = catalog.chapters.video_catalog(nid, only_ready=True)
                    ready_chapters += int(v_info.get('readyChapters') or 0)
                    for ep in v_info.get('chapters') or []:
                        ready_passages += int(ep.get('completedCount') or 0)
                self.json_response({
                    'novelCount': len(novels_list),
                    'totalChapters': total_chapters,
                    'readyChapters': ready_chapters,
                    'readyPassages': ready_passages,
                    'characterCount': total_chars,
                    'sceneCount': total_scenes,
                    'voiceRefCount': total_voices,
                    'storyModel': catalog.chapters.agent.model if catalog.chapters.agent else '',
                    'mode': 'comfy' if self.server.comfy_pool.enabled else 'demo',
                    'cluster': self.server.comfy_pool.status(force_refresh=False),
                    'ledger': catalog.ledger.stats(),
                    'scenes': all_scenes[:24],
                    'voices': all_voices[:24],
                })
            elif re.fullmatch(rf'/api/novels/({ID_PATTERN})/assets', path):
                a_match = re.fullmatch(rf'/api/novels/({ID_PATTERN})/assets', path)
                nid = a_match[1]
                book = catalog.novel(nid)
                if book is None:
                    raise ApiError('找不到该小说。', 404)
                self.json_response({'novel': {'id': book['id'], 'title': book['title']}, **catalog.chapters.assets_summary(nid)})
            elif re.fullmatch(rf'/api/novels/({ID_PATTERN})/scenes/([a-zA-Z0-9_.-]+)', path):
                s_match = re.fullmatch(rf'/api/novels/({ID_PATTERN})/scenes/([a-zA-Z0-9_.-]+)', path)
                nid, fname = s_match.groups()
                scenes_dir = catalog.chapters.scenes_directory(nid).resolve()
                target = (scenes_dir / fname).resolve()
                if not target.is_relative_to(scenes_dir) or not target.is_file():
                    raise ApiError('找不到该场景参考图。', 404)
                self.serve_file(target)
            elif re.fullmatch(rf'/api/novels/({ID_PATTERN})/voices/({CHAR_ID_PATTERN})', path):
                vc_match = re.fullmatch(rf'/api/novels/({ID_PATTERN})/voices/({CHAR_ID_PATTERN})', path)
                nid, cid = vc_match.groups()
                v_path = catalog.characters.voice_ref_path(nid, cid)
                if not v_path or not v_path.is_file():
                    raise ApiError('该角色暂无演戏声纹母带。', 404)
                self.serve_file(v_path)
            elif path == '/api/videos':
                only_ready = 'onlyReady=1' in (urlsplit(self.path).query or '')
                books = []
                for item in catalog.list_novels():
                    v_info = catalog.chapters.video_catalog(item['id'], only_ready=only_ready or True)
                    books.append({
                        'id': item['id'],
                        'title': item['title'],
                        'readyChapters': v_info['readyChapters'],
                        'totalChapters': v_info['totalChapters'],
                        'chapters': v_info['chapters'],
                    })
                self.json_response({'novels': books})
            elif path == '/api/storage':
                self.json_response(storage.default_store().stats(force=True))
            elif path == '/api/storage/presign':
                qs = parse_qs(urlsplit(self.path).query or '')
                obj_key = (qs.get('key') or [''])[0].strip()
                if not obj_key:
                    raise ApiError('缺少对象 key 参数。')
                url = storage.default_store().presign_url(obj_key)
                if not url:
                    raise ApiError('MinIO 未在线或对象不存在。', 404)
                self.json_response({'key': obj_key, 'url': url})
            elif path == '/api/qa/summary':
                self.json_response(self.server.passage_jobs.qa_summary())
            elif path == '/api/ledger':
                self.json_response(catalog.ledger.stats())
            elif path in ('/api/cluster', '/api/gpus'):
                self.json_response(self.server.comfy_pool.status(force_refresh=True))
            elif path == '/api/system/utilization':
                qs = parse_qs(urlsplit(self.path).query or '')
                since = (qs.get('since') or [None])[0]
                mon = getattr(self.server, 'monitor', None)
                if mon is None:
                    self.json_response({'samples': [], 'summary': {}, 'scheduler': None})
                else:
                    self.json_response(mon.query(since=since))
            elif re.fullmatch(rf'/api/novels/({ID_PATTERN})/videos(?:/([0-9]{{1,6}}))?', path):
                v_match = re.fullmatch(rf'/api/novels/({ID_PATTERN})/videos(?:/([0-9]{{1,6}}))?', path)
                novel_id, chap_str = v_match.groups()
                book = catalog.novel(novel_id)
                if book is None:
                    raise ApiError('找不到该小说。', 404)
                if chap_str:
                    chapter_mp4 = catalog.chapters.chapter_video_path(novel_id, int(chap_str))
                    if not chapter_mp4.is_file():
                        raise ApiError('这一章还没有合并的完整视频。', 404)
                    self.serve_file(chapter_mp4)
                else:
                    only_ready = 'onlyReady=1' in (urlsplit(self.path).query or '')
                    v_info = catalog.chapters.video_catalog(novel_id, only_ready=only_ready)
                    self.json_response({'novel': {'id': book['id'], 'title': book['title']}, **v_info})
            elif path in ('/api/project', clip_root):
                book = catalog.novel(DEMO_NOVEL)
                fallback_clip = {'id': DEMO_CLIP, 'title': '早期示例片段 (v0)'}
                self.json_response({**studio.overview(), 'novel': {'id': book['id'], 'title': book['title']},
                                    'clip': fallback_clip, 'availableClips': book['clips']})
            elif re.fullmatch(rf'/api/novels/({ID_PATTERN})/clips/(p[0-9]{{1,6}}-[0-9]{{1,6}})', path):
                clip_match = re.fullmatch(rf'/api/novels/({ID_PATTERN})/clips/(p[0-9]{{1,6}}-[0-9]{{1,6}})', path)
                novel_id, clip_id = clip_match.groups()
                book = catalog.novel(novel_id)
                parsed = self.server.passage_studio.parse_clip_id(clip_id)
                if book is None or not parsed:
                    raise ApiError('找不到该片段。', 404)
                key = (novel_id, parsed[0], parsed[1])
                self.json_response({
                    **self.server.passage_studio.overview(key),
                    'novel': {'id': book['id'], 'title': book['title']},
                    'clip': {'id': clip_id, 'title': f'第{parsed[0]}章 · 片段 {parsed[1]}'},
                    'availableClips': book['clips'],
                    'qaReport': self.server.passage_jobs.read_qa_report(key),
                })
            elif path.startswith('/media/passages/'):
                resolved = self.server.passage_studio.media_path(path)
                if resolved is None:
                    raise ApiError('找不到该素材。', 404)
                self.serve_file(resolved)
            elif path.startswith('/media/'):
                self.serve_file(studio.media_path(path))
            elif path.startswith('/api/'):
                raise ApiError('找不到这个操作。', 404)
            else:
                page = path in (
                    '/', '/console', '/console/', '/market', '/market/', '/assets', '/assets/',
                    '/cluster', '/cluster/', '/qa', '/qa/', '/videos', '/videos/',
                ) or re.fullmatch(
                    rf'/novels/{ID_PATTERN}(?:/videos|/clips/(?:{re.escape(DEMO_CLIP)}|p[0-9]{{1,6}}-[0-9]{{1,6}}))?/?', path)
                asset = DIST / ('index.html' if page else path.lstrip('/'))
                if not asset.resolve().is_relative_to(DIST):
                    raise ApiError('找不到页面。', 404)
                self.serve_file(asset)
            return
        passage_shot = re.fullmatch(
            rf'/api/novels/({ID_PATTERN})/clips/(p[0-9]{{1,6}}-[0-9]{{1,6}})/shots/(\d{{1,6}})/(jobs|retry|approve)', path)
        if passage_shot:
            novel_id, clip_id, idx_str, operation = passage_shot.groups()
            parsed = self.server.passage_studio.parse_clip_id(clip_id)
            if catalog.novel(novel_id) is None or not parsed:
                raise ApiError('找不到该片段。', 404)
            key, index, data = (novel_id, parsed[0], parsed[1]), int(idx_str), self.body()
            p_studio = self.server.passage_studio
            if operation == 'jobs':
                self.json_response(p_studio.schedule(key, index, data), 202)
            elif operation == 'retry':
                self.json_response(p_studio.retry(key, index, data.get('id')), 202)
            else:
                job_id, expected = data.get('id'), data.get('expected')
                if any(value is not None and not isinstance(value, str) for value in (job_id, expected)):
                    raise ApiError('版本 ID 无效。')
                p_studio.approve(key, index, job_id, expected)
                self.json_response({'ok': True})
            return
        match = re.fullmatch(rf'(?:{re.escape(clip_root)}|/api)/shots/(\d{{1,6}})/(jobs|retry|approve)', path)
        if not match:
            raise ApiError('找不到这个操作。', 404)
        index, operation, data = int(match[1]), match[2], self.body()
        studio.shot(index)
        if operation == 'jobs':
            self.json_response(studio.schedule(index, data), 202)
        elif operation == 'retry':
            self.json_response(studio.retry(index, data.get('id')), 202)
        else:
            job_id, expected = data.get('id'), data.get('expected')
            if any(value is not None and not isinstance(value, str) for value in (job_id, expected)):
                raise ApiError('版本 ID 无效。')
            studio.approve(index, job_id, expected)
            self.json_response({'ok': True})

    def handle_request(self):
        try:
            self.route()
        except ApiError as error:
            self.json_response({'error': str(error)}, error.status)
        except (ConnectionResetError, BrokenPipeError):
            pass
        except Exception:
            traceback.print_exc()
            self.json_response({'error': '工作台遇到错误，请检查后端日志。'}, 500)

    do_GET = do_HEAD = do_POST = do_DELETE = handle_request


def _load_dotenv(env_path):
    """Load KEY=VALUE pairs from project .env without overriding explicitly set environment variables."""
    if not env_path.is_file():
        return
    for raw in env_path.read_text(encoding='utf-8').splitlines():
        line = raw.strip()
        if not line or line.startswith('#') or '=' not in line:
            continue
        key, val = line.split('=', 1)
        key = key.strip()
        val = val.strip().strip('"').strip("'")
        if key and key not in os.environ:
            os.environ[key] = val


def main():
    _load_dotenv(ROOT.parent / '.env')
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--port', type=int, default=8765)
    parser.add_argument('--data-dir', type=Path, default=Path(os.environ.get('STORY_DATA_DIR') or (ROOT / 'data')))
    parser.add_argument('--sample-dir', type=Path, default=ROOT / 'sample')
    parser.add_argument('--sample-source', type=Path, default=ROOT.parent.parent / '破壁三体.txt',
                        help='可选，示例小说的本地原稿路径')
    parser.add_argument('--comfy-url', help='已连通的 ComfyUI 地址，例如 http://127.0.0.1:18188')
    parser.add_argument('--story-model', default=os.environ.get('STORY_MODEL'),
                        help='用于分镜起稿的模型名，或设置 STORY_MODEL')
    parser.add_argument('--story-api-url', default=os.environ.get(
        'STORY_API_URL', 'https://api.openai.com/v1/chat/completions'),
        help='支持 Chat Completions JSON 模式的完整接口地址')
    parser.add_argument('--ollama', metavar='MODEL',
                        help='快捷接入本机 Ollama 模型，例如 --ollama qwen3.5:4b')
    args = parser.parse_args()
    if args.ollama:
        args.story_model = args.ollama
        args.story_api_url = 'http://127.0.0.1:11434/v1/chat/completions'
    agent = None
    if args.story_model:
        url = urlsplit(args.story_api_url)
        local = url.hostname in ('127.0.0.1', 'localhost', '::1')
        if (not url.hostname or url.username or url.password or url.fragment or url.query
                or (url.scheme != 'https' and not (local and url.scheme == 'http'))):
            parser.error('分镜模型地址需要是 HTTPS，或本机 HTTP 地址。')
        key = os.environ.get('STORY_API_KEY')
        if not key and not local:
            parser.error('远程分镜模型需要通过 STORY_API_KEY 配置密钥。')
        agent = StoryboardAgent(args.story_model, args.story_api_url, key)
    if args.comfy_url and args.comfy_url.strip().lower() != 'auto':
        for single_url in args.comfy_url.split(','):
            parsed = urlsplit(single_url.strip())
            if parsed.scheme not in ('http', 'https') or not parsed.hostname or parsed.query or parsed.fragment:
                parser.error('--comfy-url 需要是 auto、单个 HTTP(S) 地址或逗号分隔的多卡地址。')
    if not all(shutil.which(name) or Path(name).is_file() for name in (media.ffmpeg_bin(), media.ffprobe_bin())):
        parser.error('请将 FFmpeg 和 ffprobe 放在 PATH 中，或通过 FFMPEG_BIN / FFPROBE_BIN 指定路径。')
    if not (args.sample_dir / 'plan.json').is_file():
        parser.error('找不到演示项目。请保留 backend/sample。')
    data_dir = args.data_dir.resolve()
    comfy_pool = ComfyPool(args.comfy_url, data_dir / 'cluster_nodes.json')
    primary_comfy = comfy_pool.primary_url()
    with ThreadingHTTPServer(('127.0.0.1', args.port), Handler) as server:
        server.catalog = Catalog(data_dir, args.sample_dir.resolve(), args.sample_source.resolve())
        server.scheduler = PipelineScheduler(server.catalog.connect)
        server.studio = Studio(server.catalog.assets, server.catalog.jobs, primary_comfy)
        server.studio.worker = ThreadPoolExecutor(max_workers=8)
        server.comfy_pool = comfy_pool
        server.catalog.chapters.agent = agent
        server.passage_jobs = PassageJobs(server.catalog.chapters, server.studio.worker, server.catalog.assets,
                                          primary_comfy, ledger=server.catalog.ledger, comfy_pool=comfy_pool,
                                          scheduler=server.scheduler)
        server.chapter_automator = ChapterAutomator(server.catalog.chapters, server.passage_jobs)
        server.passage_studio = PassageClipStudio(server.catalog.chapters, server.catalog.assets,
                                                  server.studio.worker, primary_comfy,
                                                  ledger=server.catalog.ledger, comfy_pool=comfy_pool)
        server.speech_engine = SpeechEngine(data_dir / 'speech_cache')
        server.lipsync_engine = LipSyncEngine()
        server.monitor = ResourceMonitor(data_dir / 'logs', scheduler=server.scheduler)
        server.monitor.start()
        print(f'http://127.0.0.1:{args.port}  {"ComfyUI-Pool" if args.comfy_url else "本地演示"}', flush=True)
        try:
            server.serve_forever()
        except KeyboardInterrupt:
            pass
        finally:
            server.monitor.stop()
            server.scheduler.shutdown(wait=False)


if __name__ == '__main__':
    main()