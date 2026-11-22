"""Media and ComfyUI helpers adapted from the original Story Studio pipeline."""
import copy
import json
import mimetypes
import os
import re
import shutil
import subprocess
import time
import uuid
from urllib.error import HTTPError, URLError
from urllib.parse import urlencode, urlsplit
from urllib.request import ProxyHandler, Request, build_opener, urlopen

SHOT_SECONDS = 5
MIN_SHOT_SECONDS = 4
MAX_SHOT_SECONDS = 8


def request(url, payload=None, headers=None, timeout=30):
    request_headers = dict(headers or {})
    if isinstance(payload, dict):
        payload = json.dumps(payload, ensure_ascii=False).encode('utf-8')
        request_headers['Content-Type'] = 'application/json'
    call = Request(url, data=payload, headers=request_headers)
    opener = urlopen
    if urlsplit(url).hostname in ('127.0.0.1', 'localhost', '::1'):
        opener = build_opener(ProxyHandler({})).open
    try:
        return opener(call, timeout=timeout)
    except HTTPError as error:
        detail = error.read(2048).decode('utf-8', errors='replace')
        raise RuntimeError(f'{call.get_method()} {urlsplit(url).path}: HTTP {error.code} {detail}') from error
    except (URLError, TimeoutError) as error:
        host = urlsplit(url).netloc
        raise RuntimeError(f'无法连接 {host} ({urlsplit(url).path}): {error}') from error


def request_json(url, payload=None, headers=None, timeout=30):
    with request(url, payload, headers, timeout) as response:
        try:
            return json.load(response)
        except (json.JSONDecodeError, UnicodeDecodeError) as error:
            raise ValueError(f'{urlsplit(url).path} 返回的内容不是 JSON。') from error


def probe(video, entries, input_format=None):
    format_args = ['-f', input_format] if input_format else []
    return json.loads(subprocess.check_output([
        'ffprobe', '-v', 'error', *format_args, '-show_entries', entries, '-of', 'json', str(video),
    ]))


def ffmpeg(*args, cwd=None):
    subprocess.run(['ffmpeg', '-nostdin', '-hide_banner', '-loglevel', 'error', *args],
                   cwd=cwd, check=True)


def read_template(video):
    tags = probe(video, 'format_tags=prompt').get('format', {}).get('tags', {})
    if 'prompt' not in tags:
        raise ValueError('原片没有 ComfyUI API 参数。请使用 ComfyUI 保存的原始 MP4。')
    graph = json.loads(tags['prompt'])
    return graph, workflow_roles(graph)


def workflow_roles(graph):
    roles = {}
    for role, name in [('h3', 'MiniMaxH3ImageToVideo'), ('save', 'SaveVideo'), ('noise', 'RandomNoise')]:
        matches = [node_id for node_id, node in graph.items() if node['class_type'] == name]
        if len(matches) != 1:
            raise ValueError(f'需要且只需要一个 {name} 节点，当前模板有 {len(matches)} 个。')
        roles[role] = matches[0]
    audio_vaes = [node_id for node_id, node in graph.items()
                  if node['class_type'] == 'VAELoader' and 'audio' in node.get('inputs', {}).get('vae_name', '').lower()]
    if audio_vaes:
        roles['audio_vae'] = audio_vaes[0]
    return roles


def make_workflow(template, roles, shot, uploaded_image, run_id, offset, mode='i2v',
                  duration=None, uploaded_last_image=None, quality='fast'):
    graph = copy.deepcopy(template)
    target_sec = float(duration if duration is not None else SHOT_SECONDS)
    for node in graph.values():
        title = node.get('_meta', {}).get('title', '').lower()
        if node.get('class_type') == 'PrimitiveFloat' and 'duration' in title:
            node['inputs']['value'] = target_sec
        elif node.get('class_type') == 'PrimitiveBoolean' and 'lightning' in title:
            node['inputs']['value'] = (quality != 'high')
    h3_id = roles['h3']
    h3 = graph[h3_id]['inputs']
    h3.pop('first_frame', None)
    h3.pop('last_frame', None)
    numeric_ids = [int(node_id) for node_id in graph if node_id.isdecimal()]
    next_id = max(numeric_ids, default=0)
    if uploaded_image:
        next_id += 1
        image_id = str(next_id)
        graph[image_id] = {'class_type': 'LoadImage', 'inputs': {'image': uploaded_image}}
        if mode == 'ref2v':
            graph[h3_id] = {
                'class_type': 'MiniMaxH3ReferenceToVideo',
                'inputs': {
                    'clip': h3['clip'],
                    'vae': h3['vae'],
                    'audio_vae': [roles.get('audio_vae', '140:120'), 0],
                    'prompt': shot['prompt'],
                    'width': h3['width'],
                    'height': h3['height'],
                    'length': h3['length'],
                    'ref_image_size': 'match',
                    'ref_images.ref_image_1': [image_id, 0],
                },
            }
        else:
            h3['prompt'] = shot['prompt']
            h3['first_frame'] = [image_id, 0]
            if uploaded_last_image:
                next_id += 1
                last_id = str(next_id)
                graph[last_id] = {'class_type': 'LoadImage', 'inputs': {'image': uploaded_last_image}}
                h3['last_frame'] = [last_id, 0]
    else:
        h3['prompt'] = shot['prompt']
    save = graph[roles['save']]['inputs']
    save.pop('video-preview', None)
    save['filename_prefix'] = f'video/santi_{run_id}/{shot["name"]}'
    noise = graph[roles['noise']]['inputs']
    noise['noise_seed'] = (noise['noise_seed'] + offset) % (2 ** 64)
    return graph


def upload_frame(base, image):
    boundary = uuid.uuid4().hex
    content_type = mimetypes.guess_type(image.name)[0] or 'image/png'
    body = (f'--{boundary}\r\nContent-Disposition: form-data; name="image"; filename="{image.name}"\r\n'
            f'Content-Type: {content_type}\r\n\r\n').encode('ascii')
    body += image.read_bytes() + f'\r\n--{boundary}--\r\n'.encode('ascii')
    result = request_json(base + '/upload/image', body, {
        'Content-Type': f'multipart/form-data; boundary={boundary}',
    })
    return '/'.join(part for part in [result.get('subfolder'), result['name']] if part)


class ComfyGenerationError(RuntimeError):
    """ComfyUI returned a terminal failure for this prompt."""


def wait_for_mp4(base, prompt_id, save_node, timeout):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        record = request_json(f'{base}/history/{prompt_id}').get(prompt_id, {})
        status = record.get('status', {})
        if status.get('status_str') == 'error':
            messages = status.get('messages', [])
            raise ComfyGenerationError(f'ComfyUI 生成失败 ({prompt_id}): {messages[-1:]!r}')
        outputs = record.get('outputs', {}).get(save_node, {})
        for items in outputs.values():
            if isinstance(items, list):
                for item in items:
                    if isinstance(item, dict) and item.get('filename', '').lower().endswith('.mp4'):
                        return item
        if status.get('completed'):
            raise RuntimeError(f'任务 {prompt_id} 已完成，但保存节点没有返回 MP4。')
        time.sleep(2)
    raise RuntimeError(f'等待超时，云端任务可能仍在运行。任务 ID：{prompt_id}')


def download_mp4(base, item, target):
    params = urlencode({'filename': item['filename'], 'subfolder': item.get('subfolder', ''),
                        'type': item.get('type', 'output')})
    pending = target.with_suffix('.part')
    with request(base + '/view?' + params, timeout=90) as response, pending.open('wb') as file:
        shutil.copyfileobj(response, file)
    info = probe(pending, 'stream=codec_type')
    if not any(stream['codec_type'] == 'video' for stream in info.get('streams', [])):
        raise ValueError(f'下载的文件没有视频流：{pending}')
    pending.replace(target)


_SPEECH_META_WORDS = re.compile(r'清了清嗓子|语气[平淡严肃激怒冰冷轻蔑]*地?|声音[洪亮低沉嘶哑]*[且充满]*[威胁力力量]*|带着[挑战嘲讽]*意味|缓缓开口|厉声咆哮|大声喝止|大谈特谈')


def compose_h3_prompt(shot, body, char_info=None, wf_mode='i2v', first_frame=None, allow_audio=True):
    """Build a unified MiniMax H3 prompt with scene lock, background isolation, and strict lip-sync control."""
    scene = (shot.get('scene') or '').strip()
    dialogue = (shot.get('dialogue') or '').strip() if allow_audio else ''
    tone = (shot.get('tone') or '').strip() or '清晰自然地'
    clean_body = (body or '').strip()
    press_scene = any(k in (scene + clean_body) for k in ('记者', '发布', '相机', '闪光灯', '话筒'))
    neg_visual = '画面无任何文字、标识或字幕，动作连贯有力不僵硬站桩。' if press_scene else '画面无记者、无摄影机、无闪光灯、无多余月亮、无任何文字、标识和字幕，动作连贯有力不僵硬站桩。'
    scene_prefix = f'【固定统一场景：{scene}】' if scene and scene not in clean_body else ''

    if dialogue:
        spoken = re.sub(r'[…\.]{2,}', '，', dialogue).strip('， ') or dialogue
        clean_body = _SPEECH_META_WORDS.sub('神情自然动作连贯', clean_body)
        speaker_label = '<Subject 1>' if (wf_mode == 'ref2v' and first_frame and char_info) else (
            char_info['name'] if char_info else '主讲话人'
        )
        speech_rule = (
            f'Only {speaker_label} clearly speaks this single line once at calm natural pace with accurate lip sync, '
            f'then immediately closes mouth quietly with zero extra words; all listeners stay silent with closed lips: '
            f'<d>[Chinese] {spoken}</d> '
        )
        soundscape = 'Clean clear single dialogue voice only, silent before and after the line, no background chatter, no groans.'
    else:
        speech_rule = (
            'Silent reaction shot with ZERO speech: every person on screen keeps lips firmly pressed closed the entire clip, '
            'NO mouth opening, NO talking, NO miming speech. '
        )
        soundscape = 'Pure quiet room tone only. Zero speech, zero voices, zero sighs or groans.'

    if wf_mode == 'ref2v' and first_frame and char_info:
        body_ref = clean_body.replace(char_info['name'], '<Subject 1>')
        if '<Subject 1>' not in body_ref:
            body_ref = '<Subject 1> ' + body_ref
        bg_rule = (
            'ONLY copy the face, glasses, hairstyle and outfit from <Picture 1>. '
            'STRICTLY IGNORE and DO NOT copy any background room, crowds, cameras, microphones or spotlights from <Picture 1>; '
            'place <Subject 1> completely inside the locked scene below.'
        )
        return (
            f'subject_definitions:\n'
            f'<Subject 1> is {char_info["name"]}, {char_info["appearance"]} {bg_rule}\n'
            f'detailed_description:\n{speech_rule}{scene_prefix}{body_ref} {neg_visual}\n'
            f'overall_soundscape:\n{soundscape}\n'
            f'non_diegetic_music:\nN/A'
        )
    char_note = (f"{char_info['name']}（{char_info['appearance']}）。"
                 if char_info and char_info['appearance'] not in clean_body else '')
    return (
        f'{speech_rule}{scene_prefix}{char_note}{clean_body} {neg_visual}\n'
        f'overall_soundscape:\n{soundscape}'
    )


def extract_frame(source, target, reference=False, shot_seconds=None):
    # Match the exact final frame kept by assemble_shots trim so continue cuts have zero frame jump.
    pending = target.with_name(target.stem + '.part.png')
    if reference:
        ffmpeg('-y', '-ss', '0.8', '-i', str(source), '-map', '0:v:0', '-frames:v', '1', '-update', '1', str(pending))
    else:
        target_dur = float(shot_seconds if shot_seconds is not None else SHOT_SECONDS)
        dur = float(probe(source, 'format=duration').get('format', {}).get('duration', 0) or 0)
        seek = max(0.0, min(dur - 0.05, target_dur - 0.042)) if dur > 0.1 else 0.0
        ffmpeg('-y', '-ss', f'{seek:.3f}', '-i', str(source), '-map', '0:v:0', '-frames:v', '1', '-update', '1', str(pending))
    pending.replace(target)


def extract_frame_at(source, target, seconds):
    """Extract a single PNG frame at an arbitrary timestamp inside source."""
    pending = target.with_name(target.stem + '.part.png')
    dur = float(probe(source, 'format=duration').get('format', {}).get('duration', 0) or 0)
    seek = max(0.0, min(max(0.0, dur - 0.042), float(seconds))) if dur > 0.05 else 0.0
    ffmpeg('-y', '-ss', f'{seek:.3f}', '-i', str(source), '-map', '0:v:0', '-frames:v', '1', '-update', '1', str(pending))
    pending.replace(target)


def _normalize_patch_segments(source, target, middle_filter, middle_inputs, start_sec, end_sec, total_sec):
    meta = probe(source, 'stream=codec_type,width,height')
    v_stream = next(s for s in meta['streams'] if s['codec_type'] == 'video')
    width, height = v_stream['width'] // 2 * 2, v_stream['height'] // 2 * 2
    has_audio = any(s['codec_type'] == 'audio' for s in meta['streams'])
    inputs = ['-y', '-i', str(source.resolve()), *middle_inputs]
    filters, parts = [], []
    if start_sec > 0.04:
        filters.append(
            f'[0:v:0]fps=24,scale={width}:{height},setsar=1,format=yuv420p,'
            f'trim=start=0:end={start_sec:.3f},setpts=PTS-STARTPTS[vleft]'
        )
        parts.append('[vleft]')
    filters.append(middle_filter.format(width=width, height=height))
    parts.append('[vmid]')
    if end_sec < total_sec - 0.04:
        filters.append(
            f'[0:v:0]fps=24,scale={width}:{height},setsar=1,format=yuv420p,'
            f'trim=start={end_sec:.3f}:end={total_sec:.3f},setpts=PTS-STARTPTS[vright]'
        )
        parts.append('[vright]')
    filters.append(''.join(parts) + f'concat=n={len(parts)}:v=1:a=0,fps=24,trim=duration={total_sec:.3f},setpts=PTS-STARTPTS[v]')
    if has_audio:
        a_args = ['-map', '[v]', '-map', '0:a:0', '-af', f'aformat=sample_rates=48000:channel_layouts=stereo,apad,atrim=duration={total_sec:.3f}']
    else:
        inputs += ['-f', 'lavfi', '-i', 'anullsrc=r=48000:cl=stereo']
        a_args = ['-map', '[v]', '-map', f'{len(middle_inputs) // 2 + 1}:a:0']
    pending = target.with_suffix('.part.mp4')
    ffmpeg(*inputs, '-filter_complex', ';'.join(filters), *a_args, '-t', f'{total_sec:g}',
           '-c:v', 'libx264', '-threads', '2', '-preset', 'fast', '-crf', '19', '-c:a', 'aac',
           '-movflags', '+faststart', pending.name, cwd=target.parent)
    pending.replace(target)


def repair_frames_blend(source, target, start_sec, end_sec, total_sec):
    """Repair a short frame glitch locally using smooth boundary interpolation with zero GPU inference."""
    target.parent.mkdir(parents=True, exist_ok=True)
    patch_dur = max(0.08, end_sec - start_sec)
    frame_a = target.with_name(f'.{target.stem}_a.png')
    frame_b = target.with_name(f'.{target.stem}_b.png')
    t_a = max(0.0, start_sec - 0.04) if start_sec > 0.04 else min(total_sec - 0.04, end_sec)
    t_b = min(total_sec - 0.04, end_sec) if end_sec < total_sec - 0.04 else t_a
    extract_frame_at(source, frame_a, t_a)
    extract_frame_at(source, frame_b, t_b)
    try:
        mid_inputs = ['-loop', '1', '-t', f'{patch_dur:.3f}', '-i', str(frame_a.resolve()),
                      '-loop', '1', '-t', f'{patch_dur:.3f}', '-i', str(frame_b.resolve())]
        mid_filter = (
            f'[1:v:0]fps=24,scale={{width}}:{{height}},setsar=1,format=yuv420p[fa];'
            f'[2:v:0]fps=24,scale={{width}}:{{height}},setsar=1,format=yuv420p[fb];'
            f'[fa][fb]xfade=transition=fade:duration={patch_dur:.3f}:offset=0,trim=duration={patch_dur:.3f},setpts=PTS-STARTPTS[vmid]'
        )
        _normalize_patch_segments(source, target, mid_filter, mid_inputs, start_sec, end_sec, total_sec)
    finally:
        frame_a.unlink(missing_ok=True)
        frame_b.unlink(missing_ok=True)


def splice_video_patch(source, bridge, target, start_sec, end_sec, total_sec):
    """Replace only [start_sec, end_sec] in source with a newly rendered FL2V bridge clip."""
    target.parent.mkdir(parents=True, exist_ok=True)
    patch_dur = max(0.08, end_sec - start_sec)
    bridge_dur = float(probe(bridge, 'format=duration').get('format', {}).get('duration', 0) or patch_dur)
    speed = max(0.25, min(4.0, patch_dur / bridge_dur)) if bridge_dur > 0.05 else 1.0
    mid_inputs = ['-i', str(bridge.resolve())]
    mid_filter = (
        f'[1:v:0]setpts={speed:.6f}*PTS,fps=24,scale={{width}}:{{height}}:force_original_aspect_ratio=decrease:'
        f'force_divisible_by=2,pad={{width}}:{{height}}:(ow-iw)/2:(oh-ih)/2,setsar=1,format=yuv420p,'
        f'tpad=stop_mode=clone:stop_duration={patch_dur:.3f},trim=duration={patch_dur:.3f},setpts=PTS-STARTPTS[vmid]'
    )
    _normalize_patch_segments(source, target, mid_filter, mid_inputs, start_sec, end_sec, total_sec)


def recover_task(base, client_id):
    queue = request_json(base + '/queue')
    history = request_json(base + '/history?max_items=100')
    items = [*queue.get('queue_running', []), *queue.get('queue_pending', []),
             *(entry.get('prompt', []) for entry in history.values())]
    for item in items:
        if len(item) > 3 and isinstance(item[3], dict) and item[3].get('client_id') == client_id:
            return item[1]
    return None


def ass_time(seconds):
    seconds, fraction = divmod(round(seconds * 100), 100)
    minutes, seconds = divmod(seconds, 60)
    hours, minutes = divmod(minutes, 60)
    return f'{hours}:{minutes:02d}:{seconds:02d}.{fraction:02d}'


def _wrap_ass_text(text, max_units=26.0):
    """Wrap long CJK subtitles with ASS \\N breaks so lines stay inside frame margins."""
    def _units(chunk):
        return sum(0.55 if ord(ch) < 128 else 1.0 for ch in chunk)

    if _units(text) <= max_units:
        return text
    lines, buf = [], ''
    break_chars = set('，。！？；：、,.!?;: ')
    for ch in text:
        buf += ch
        if _units(buf) >= max_units:
            split_at = -1
            for idx in range(len(buf) - 1, max(0, len(buf) // 2) - 1, -1):
                if buf[idx] in break_chars:
                    split_at = idx + 1
                    break
            if split_at > 0:
                lines.append(buf[:split_at].strip())
                buf = buf[split_at:].lstrip()
            else:
                lines.append(buf.strip())
                buf = ''
    if buf.strip():
        lines.append(buf.strip())
    return r'\N'.join(lines)


def detect_speech_end(source, max_duration=None, min_duration=2.4, tail_pad=0.45):
    """Trim awkward trailing dead air from a generated dialogue shot while keeping natural breathing room."""
    try:
        raw_dur = float(probe(source, 'format=duration').get('format', {}).get('duration', 0) or 0)
    except Exception:
        return float(max_duration or SHOT_SECONDS)
    cap = min(raw_dur, float(max_duration)) if max_duration else raw_dur
    if cap <= min_duration + 0.5:
        return round(cap, 2)
    try:
        res = subprocess.run(
            ['ffmpeg', '-nostdin', '-hide_banner', '-i', str(source),
             '-af', 'silencedetect=noise=-32dB:d=0.6', '-f', 'null', '-'],
            capture_output=True, text=True, timeout=15,
        )
    except Exception:
        return round(cap, 2)
    starts = [float(m) for m in re.findall(r'silence_start:\s*([0-9.]+)', res.stderr)]
    ends = [float(m) for m in re.findall(r'silence_end:\s*([0-9.]+)', res.stderr)]
    if not starts:
        return round(cap, 2)
    # Trailing silence is either an unclosed silence_start at clip end, or a silence_end within 0.25s of cap.
    last_start = starts[-1]
    reaches_end = len(starts) > len(ends) or (ends and ends[-1] >= cap - 0.25)
    if reaches_end and last_start >= 0.8 and (cap - last_start) >= 0.7:
        trimmed = max(min_duration, min(cap, last_start + tail_pad))
        return round(trimmed, 2)
    return round(cap, 2)


def write_ass(path, cues, width, height):
    base_size = round(height * 0.053)
    inner_size = round(height * 0.050)
    narr_size = round(height * 0.048)
    margin_v = round(height * 0.049)
    template = f'''[Script Info]
ScriptType: v4.00+
PlayResX: {width}
PlayResY: {height}
WrapStyle: 0
[V4+ Styles]
Format: Name,Fontname,Fontsize,PrimaryColour,SecondaryColour,OutlineColour,BackColour,Bold,Italic,Underline,StrikeOut,ScaleX,ScaleY,Spacing,Angle,BorderStyle,Outline,Shadow,Alignment,MarginL,MarginR,MarginV,Encoding
Style: Dialogue,Microsoft YaHei,{base_size},&H00FFFFFF,&H00FFFFFF,&H00000000,&H00000000,0,0,0,0,100,100,0,0,1,2.5,0,2,24,24,{margin_v},1
Style: Inner,Microsoft YaHei,{inner_size},&H008CE6FF,&H008CE6FF,&H00000000,&H00000000,0,-1,0,0,100,100,0,0,1,2.4,0,2,24,24,{margin_v},1
Style: Narration,Microsoft YaHei,{narr_size},&H00E2E8F0,&H00E2E8F0,&H00000000,&H00000000,0,0,0,0,100,100,0,0,1,2.2,0,2,24,24,{margin_v},1
[Events]
Format: Layer,Start,End,Style,Name,MarginL,MarginR,MarginV,Effect,Text
'''
    for cue in cues:
        style = cue.get('style') if cue.get('style') in ('Dialogue', 'Inner', 'Narration') else 'Dialogue'
        clean = cue['text'].replace('\n', ' ').replace('{', '（').replace('}', '）').replace('\\', '／')
        wrapped = _wrap_ass_text(clean)
        template += f'Dialogue: 0,{ass_time(cue["start"])},{ass_time(cue["end"])},{style},,0,0,0,,{wrapped}\n'
    path.write_text(template, encoding='utf-8-sig')


NARRATOR_VOICES = {
    'yunjian': 'zh-CN-YunjianNeural',   # 激情小说解说男声（讲故事感强）
    'yunxi': 'zh-CN-YunxiNeural',       # 青年男声（适合主角内心OS）
    'yunyang': 'zh-CN-YunyangNeural',   # 沉稳新闻男声
    'xiaoxiao': 'zh-CN-XiaoxiaoNeural', # 温暖女声
}
DEFAULT_NARRATOR_VOICE = 'yunjian'
DEFAULT_INNER_VOICE = 'yunxi'


def _narration_prosody(tone, inner=False):
    """Map plot tone description to edge-tts rate and pitch while keeping narrator/OS voice distinct."""
    t = (tone or '').strip()
    if any(k in t for k in ('震惊', '惊愕', '激动', '紧张', '急促', '暴怒', '愤怒', '高声', '危机', '沸腾')):
        return ('+18%', '+4Hz') if inner else ('+16%', '+5Hz')
    if any(k in t for k in ('低沉', '沉重', '悲', '惋惜', '绝望', '压抑', '疲惫', '严肃', '凝重', '悬疑')):
        return ('+6%', '-4Hz') if inner else ('+4%', '-6Hz')
    if any(k in t for k in ('嘲讽', '冷漠', '轻蔑', '不屑', '吐槽', '憋笑', '戏谑', '玩味', '暗骂')):
        return ('+15%', '+1Hz') if inner else ('+10%', '-3Hz')
    if any(k in t for k in ('轻松', '释然', '笃定', '坚定', '自信', '狡黠')):
        return ('+14%', '+2Hz') if inner else ('+12%', '+2Hz')
    return ('+14%', '+0Hz') if inner else ('+10%', '+0Hz')


def synthesize_narration(text, target, tone='', voice='zh-CN-YunjianNeural', inner=False):
    """Synthesize Chinese voiceover (third-person narrator or first-person inner OS)."""
    clean = (text or '').strip()
    if not clean:
        return None
    resolved_voice = NARRATOR_VOICES.get(voice, voice) if voice else (
        NARRATOR_VOICES[DEFAULT_INNER_VOICE] if inner else NARRATOR_VOICES[DEFAULT_NARRATOR_VOICE]
    )
    rate, pitch = _narration_prosody(tone, inner=inner)
    target.parent.mkdir(parents=True, exist_ok=True)
    pending = target.with_name(f'.{target.stem}-{uuid.uuid4().hex[:8]}.part{target.suffix}')
    try:
        import asyncio
        import edge_tts

        async def _run():
            await edge_tts.Communicate(clean, voice=resolved_voice, rate=rate, pitch=pitch).save(str(pending))

        asyncio.run(_run())
        if pending.is_file() and pending.stat().st_size > 0:
            pending.replace(target)
            return target
    except Exception:
        pending.unlink(missing_ok=True)
    wav_part = target.with_name(f'.{target.stem}-{uuid.uuid4().hex[:8]}.part.wav')
    script = (
        'Add-Type -AssemblyName System.Speech; '
        '$s = New-Object System.Speech.Synthesis.SpeechSynthesizer; '
        '$s.Rate = 2; '
        '$s.SetOutputToWaveFile($env:TTS_OUT); '
        '$s.Speak($env:TTS_TEXT); '
        '$s.Dispose()'
    )
    try:
        env = {**os.environ, 'TTS_OUT': str(wav_part), 'TTS_TEXT': clean}
        subprocess.run(['powershell', '-NoProfile', '-Command', script], env=env, check=True)
        wav_target = target.with_suffix('.wav')
        wav_part.replace(wav_target)
        return wav_target
    finally:
        wav_part.unlink(missing_ok=True)
        pending.unlink(missing_ok=True)
