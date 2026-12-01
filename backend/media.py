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
from http.client import HTTPException
from urllib.error import HTTPError, URLError
from urllib.parse import urlencode, urlsplit
from urllib.request import ProxyHandler, Request, build_opener, urlopen

import consistency_skills
import fonts

SHOT_SECONDS = 5
MIN_SHOT_SECONDS = 4
MAX_SHOT_SECONDS = 8


def ffmpeg_bin():
    return (os.environ.get('FFMPEG_BIN') or '').strip() or 'ffmpeg'


def ffprobe_bin():
    return (os.environ.get('FFPROBE_BIN') or '').strip() or 'ffprobe'


_NVENC_AVAIL_CACHE = {'checked': False, 'ok': False}


def has_h264_nvenc():
    """Probe whether h264_nvenc is compiled in AND runnable on the current host GPU."""
    mode = (os.environ.get('VIDEO_ENCODER') or 'auto').strip().lower()
    if mode == 'libx264':
        return False
    if mode == 'nvenc':
        return True
    if _NVENC_AVAIL_CACHE['checked']:
        return _NVENC_AVAIL_CACHE['ok']
    _NVENC_AVAIL_CACHE['checked'] = True
    try:
        enc = subprocess.run(
            [ffmpeg_bin(), '-hide_banner', '-encoders'],
            capture_output=True, text=True, timeout=5,
        )
        if 'h264_nvenc' not in (enc.stdout or ''):
            _NVENC_AVAIL_CACHE['ok'] = False
            return False
        # Verify NVENC actually initializes on this machine (avoids false positives on CPU-only hosts)
        smoke = subprocess.run(
            [
                ffmpeg_bin(), '-y', '-nostdin', '-loglevel', 'error',
                '-f', 'lavfi', '-i', 'color=c=black:s=256x256:d=0.1:r=24',
                '-frames:v', '1', '-c:v', 'h264_nvenc', '-preset', 'p3',
                '-f', 'null', '-',
            ],
            capture_output=True, text=True, timeout=6,
        )
        _NVENC_AVAIL_CACHE['ok'] = (smoke.returncode == 0)
    except Exception:
        _NVENC_AVAIL_CACHE['ok'] = False
    return _NVENC_AVAIL_CACHE['ok']


def video_encoder_args(quality='final', threads=None):
    """Return FFmpeg video encoder args: h264_nvenc (dedicated NVENC ASIC) when available, else libx264."""
    if has_h264_nvenc():
        if quality == 'preview':
            return ['-c:v', 'h264_nvenc', '-preset', 'p3', '-rc', 'vbr', '-cq', '23', '-b:v', '0']
        return ['-c:v', 'h264_nvenc', '-preset', 'p5', '-rc', 'vbr', '-cq', '20', '-b:v', '0']
    th = []
    if threads:
        th = ['-threads', str(max(1, int(threads)))]
    if quality == 'preview':
        return [*th, '-c:v', 'libx264', '-preset', 'ultrafast', '-crf', '21']
    return [*th, '-c:v', 'libx264', '-preset', 'veryfast', '-crf', '18']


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
    except (URLError, TimeoutError, HTTPException, OSError) as error:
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
        ffprobe_bin(), '-v', 'error', *format_args, '-show_entries', entries, '-of', 'json', str(video),
    ]))


def ffmpeg(*args, cwd=None):
    subprocess.run([ffmpeg_bin(), '-nostdin', '-hide_banner', '-loglevel', 'error', *args],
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
                  duration=None, uploaded_last_image=None, quality='fast',
                  uploaded_audio=None, extra_ref_images=None, guide_first_frame=None):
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
            ref_inputs = {
                'clip': h3['clip'],
                'vae': h3['vae'],
                'audio_vae': [roles.get('audio_vae', '140:120'), 0],
                'prompt': shot['prompt'],
                'width': h3['width'],
                'height': h3['height'],
                'length': h3['length'],
                'ref_image_size': 'match',
                'ref_images.ref_image_1': [image_id, 0],
            }
            for extra_idx, extra_img in enumerate(extra_ref_images or (), start=2):
                if extra_img:
                    next_id += 1
                    extra_id = str(next_id)
                    graph[extra_id] = {'class_type': 'LoadImage', 'inputs': {'image': extra_img}}
                    ref_inputs[f'ref_images.ref_image_{extra_idx}'] = [extra_id, 0]
            if uploaded_audio:
                next_id += 1
                audio_id = str(next_id)
                graph[audio_id] = {'class_type': 'LoadAudio', 'inputs': {'audio': uploaded_audio}}
                ref_inputs['ref_audios.ref_audio_1'] = [audio_id, 0]
            graph[h3_id] = {
                'class_type': 'MiniMaxH3ReferenceToVideo',
                'inputs': ref_inputs,
            }
            if guide_first_frame and os.environ.get('H3_FIRST_FRAME_GUIDE', '0') == '1':
                next_id += 1
                g_img_id = str(next_id)
                graph[g_img_id] = {'class_type': 'LoadImage', 'inputs': {'image': guide_first_frame}}
                next_id += 1
                guide_id = str(next_id)
                graph[guide_id] = {
                    'class_type': 'MiniMaxH3AddGuide',
                    'inputs': {
                        'positive': [h3_id, 0],
                        'latent': [h3_id, 1],
                        'frame_idx': 0,
                        'vae': ref_inputs['vae'],
                        'image': [g_img_id, 0],
                    },
                }
                for nid, node in graph.items():
                    if nid == guide_id:
                        continue
                    for k, v in list((node.get('inputs') or {}).items()):
                        if v == [h3_id, 0]:
                            node['inputs'][k] = [guide_id, 0]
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


def make_zimage_workflow(prompt, width=1344, height=768, seed=None, prefix='t2i/ref'):
    """Build a fast 8-step Z-Image-Turbo text-to-image ComfyUI workflow for fixed scene or clean character refs."""
    chosen_seed = int(seed) if seed is not None else (uuid.uuid4().int & ((1 << 53) - 1))
    return {
        '28': {'class_type': 'UNETLoader', 'inputs': {'unet_name': 'z_image_turbo_bf16.safetensors', 'weight_dtype': 'default'}},
        '30': {'class_type': 'CLIPLoader', 'inputs': {'clip_name': 'qwen_3_4b.safetensors', 'type': 'lumina2', 'device': 'default'}},
        '29': {'class_type': 'VAELoader', 'inputs': {'vae_name': 'ae.safetensors'}},
        '11': {'class_type': 'ModelSamplingAuraFlow', 'inputs': {'shift': 3.0, 'model': ['28', 0]}},
        '27': {'class_type': 'CLIPTextEncode', 'inputs': {'text': prompt, 'clip': ['30', 0]}},
        '33': {'class_type': 'ConditioningZeroOut', 'inputs': {'conditioning': ['27', 0]}},
        '13': {'class_type': 'EmptySD3LatentImage', 'inputs': {'width': int(width), 'height': int(height), 'batch_size': 1}},
        '3': {
            'class_type': 'KSampler',
            'inputs': {
                'seed': chosen_seed, 'steps': 8, 'cfg': 1.0,
                'sampler_name': 'res_multistep', 'scheduler': 'simple', 'denoise': 1.0,
                'model': ['11', 0], 'positive': ['27', 0], 'negative': ['33', 0], 'latent_image': ['13', 0],
            },
        },
        '8': {'class_type': 'VAEDecode', 'inputs': {'samples': ['3', 0], 'vae': ['29', 0]}},
        '9': {'class_type': 'SaveImage', 'inputs': {'filename_prefix': prefix, 'images': ['8', 0]}},
    }


def make_zimage_img2img_workflow(uploaded_image, prompt, denoise=0.35, seed=None, prefix='i2i/kf'):
    """Build an 8-step Z-Image-Turbo image-to-image workflow for lighting/edge fusion of composed keyframes."""
    wf = make_zimage_workflow(prompt, seed=seed, prefix=prefix)
    wf['12'] = {'class_type': 'LoadImage', 'inputs': {'image': uploaded_image}}
    wf['13'] = {'class_type': 'VAEEncode', 'inputs': {'pixels': ['12', 0], 'vae': ['29', 0]}}
    wf['3']['inputs']['denoise'] = max(0.10, min(0.85, float(denoise)))
    return wf


def generate_img2img_ref(base, source_image, prompt, target, denoise=0.35, seed=None, prefix='i2i/kf', timeout=240):
    """Upload a composed raw keyframe and run Z-Image-Turbo img2img lighting/edge fusion on cloud ComfyUI."""
    target.parent.mkdir(parents=True, exist_ok=True)
    uploaded = upload_frame(base, source_image)
    wf = make_zimage_img2img_workflow(uploaded, prompt, denoise=denoise, seed=seed, prefix=prefix)
    client_id = f'i2i-{uuid.uuid4().hex[:10]}'
    res = queue_prompt(base, wf, client_id)
    prompt_id = res.get('prompt_id')
    if not prompt_id:
        raise RuntimeError('Z-Image-Turbo img2img 未返回 prompt_id。')
    item = wait_for_image(base, prompt_id, save_node='9', timeout=timeout)
    download_image(base, item, target)
    return target


def wait_for_image(base, prompt_id, save_node='9', timeout=240):
    deadline = time.monotonic() + timeout
    consecutive_errors = 0
    while time.monotonic() < deadline:
        try:
            record = request_json(f'{base}/history/{prompt_id}', timeout=20).get(prompt_id, {})
            consecutive_errors = 0
        except (RuntimeError, OSError, HTTPException):
            consecutive_errors += 1
            if consecutive_errors >= 12:
                raise
            time.sleep(2)
            continue
        status = record.get('status', {})
        if status.get('status_str') == 'error':
            raise ComfyGenerationError(f'ComfyUI 出图失败 ({prompt_id}): {status.get("messages", [])[-1:]!r}')
        outputs = record.get('outputs', {}).get(save_node, {})
        for items in outputs.values():
            if isinstance(items, list):
                for item in items:
                    if isinstance(item, dict) and item.get('filename', '').lower().endswith(('.png', '.jpg', '.jpeg', '.webp')):
                        return item
        if status.get('completed'):
            raise RuntimeError(f'出图任务 {prompt_id} 已完成，但未返回图片。')
        time.sleep(1.5)
    raise RuntimeError(f'等待文生图超时：{prompt_id}')


def download_image(base, item, target):
    params = urlencode({'filename': item['filename'], 'subfolder': item.get('subfolder', ''),
                        'type': item.get('type', 'output')})
    target.parent.mkdir(parents=True, exist_ok=True)
    pending = target.with_suffix('.part')
    last_err = None
    for attempt in range(4):
        try:
            with request(base + '/view?' + params, timeout=60) as response, pending.open('wb') as file:
                shutil.copyfileobj(response, file)
            if pending.stat().st_size < 1000:
                raise ValueError(f'下载的图片文件过小：{pending}')
            pending.replace(target)
            return target
        except (RuntimeError, OSError, HTTPException) as err:
            last_err = err
            pending.unlink(missing_ok=True)
            if attempt < 3:
                time.sleep(2)
    raise last_err


def generate_ref_image(base, prompt, target, width=1344, height=768, seed=None, prefix='t2i/ref'):
    """Generate and cache a photorealistic scene or clean character reference image via cloud Z-Image-Turbo."""
    if target.is_file() and target.stat().st_size > 4000:
        return target
    wf = make_zimage_workflow(prompt, width=width, height=height, seed=seed, prefix=prefix)
    res = request_json(base + '/prompt', {'prompt': wf, 'client_id': f't2i-{uuid.uuid4().hex[:8]}'})
    pid = res.get('prompt_id')
    if not pid:
        raise RuntimeError('ComfyUI 未返回文生图任务编号。')
    item = wait_for_image(base, pid, save_node='9', timeout=240)
    return download_image(base, item, target)


def upload_file(base, path, upload_name=None):
    """Upload an image or audio asset to ComfyUI input/ using an ASCII-safe multipart filename."""
    raw_name = upload_name or path.name
    suffix = path.suffix.lower() or '.bin'
    safe_name = re.sub(r'[^A-Za-z0-9_.-]+', '_', raw_name).strip('._')
    if not safe_name or not safe_name.endswith(suffix):
        safe_name = f'asset_{uuid.uuid4().hex[:10]}{suffix}'
    boundary = uuid.uuid4().hex
    content_type = mimetypes.guess_type(safe_name)[0] or 'application/octet-stream'
    body = (f'--{boundary}\r\nContent-Disposition: form-data; name="image"; filename="{safe_name}"\r\n'
            f'Content-Type: {content_type}\r\n\r\n').encode('ascii')
    body += path.read_bytes() + f'\r\n--{boundary}--\r\n'.encode('ascii')
    last_err = None
    for attempt in range(4):
        try:
            result = request_json(base + '/upload/image', body, {
                'Content-Type': f'multipart/form-data; boundary={boundary}',
            })
            return '/'.join(part for part in [result.get('subfolder'), result['name']] if part)
        except (RuntimeError, OSError, HTTPException) as err:
            last_err = err
            if attempt < 3:
                time.sleep(2)
    raise last_err


def upload_frame(base, image):
    return upload_file(base, image)


class ComfyGenerationError(RuntimeError):
    """ComfyUI returned a terminal failure for this prompt."""


def wait_for_mp4(base, prompt_id, save_node, timeout):
    deadline = time.monotonic() + timeout
    consecutive_errors = 0
    while time.monotonic() < deadline:
        try:
            record = request_json(f'{base}/history/{prompt_id}', timeout=20).get(prompt_id, {})
            consecutive_errors = 0
        except RuntimeError:
            consecutive_errors += 1
            if consecutive_errors >= 12:
                raise
            time.sleep(3)
            continue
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
    last_err = None
    for attempt in range(4):
        try:
            with request(base + '/view?' + params, timeout=90) as response, pending.open('wb') as file:
                shutil.copyfileobj(response, file)
            info = probe(pending, 'stream=codec_type')
            if not any(stream['codec_type'] == 'video' for stream in info.get('streams', [])):
                raise ValueError(f'下载的文件没有视频流：{pending}')
            pending.replace(target)
            return
        except (RuntimeError, OSError, HTTPException) as err:
            last_err = err
            pending.unlink(missing_ok=True)
            if attempt < 3:
                time.sleep(2)
    raise last_err


_SPEECH_META_WORDS = re.compile(r'清了清嗓子|语气[平淡严肃激怒冰冷轻蔑]*地?|声音[洪亮低沉嘶哑]*[且充满]*[威胁力力量]*|带着[挑战嘲讽]*意味|缓缓开口|厉声咆哮|大声喝止|大谈特谈')


def _sync_h3_audio_tags(h3_prompt, has_ref_audio):
    """Ensure pre-compiled 6-section H3 prompts stay consistent with whether <Audio 1> is attached."""
    text = (h3_prompt or '').strip()
    if not text:
        return ''
    if has_ref_audio:
        if '<Audio 1>' not in text and 'subject_definitions:' in text:
            text = text.replace(
                'subject_definitions:\n',
                'subject_definitions:\n<Audio 1> is the voice-timbre reference for <Subject 1> (S1), containing a spoken Chinese vocal layer.\n',
                1,
            )
            if 'retention_analysis:' in text:
                text = text.replace(
                    'retention_analysis:\n',
                    'retention_analysis:\n<Audio 1>: reference - its vocal timbre guides the Chinese dialogue delivery of <Subject 1> without copying the original signal.\n',
                    1,
                )
            text = text.replace('[reference generation]', '[reference generation + audio reference]', 1)
    else:
        if '<Audio 1>' in text:
            lines = [ln for ln in text.splitlines() if not ln.lstrip().startswith('<Audio 1>')]
            text = '\n'.join(lines)
            text = text.replace('[reference generation + audio reference]', '[reference generation]')
            text = re.sub(r'\s*referenced from <Audio 1>', '', text)
            text = re.sub(r'\s*using the voice timbre of <Audio 1>', '', text)
            text = re.sub(r'\s*with the voice timbre of <Audio 1>', '', text)
            text = text.replace('<Audio 1>', 'a clear natural Chinese voice')
    return text


def _character_wears_glasses(char_info):
    if not isinstance(char_info, dict):
        return False
    appearance = str(char_info.get('appearance') or '')
    low = appearance.lower()
    return ('眼镜' in appearance) or ('glasses' in low) or ('spectacles' in low)


def _sanitize_h3_character_traits(h3_prompt, char_info):
    """Prevent accidental appearance leaks (e.g., stray 'glasses/' template token on non-glasses characters)."""
    if not h3_prompt or not isinstance(char_info, dict):
        return h3_prompt
    if _character_wears_glasses(char_info):
        return h3_prompt
    cleaned = re.sub(r'\bglasses\s*/\s*', '', h3_prompt, flags=re.IGNORECASE)
    cleaned = re.sub(r',\s*glasses\b', '', cleaned, flags=re.IGNORECASE)
    cleaned = re.sub(r'\bwith\s+(?:thin\s+)?(?:gold-rimmed\s+)?glasses\b', 'clear uncovered eyes', cleaned, flags=re.IGNORECASE)
    cleaned = re.sub(r'\bno\s+glasses\b', 'clear uncovered eyes', cleaned, flags=re.IGNORECASE)
    return cleaned


def _ensure_no_text_rule(h3_prompt):
    text = (h3_prompt or '').strip()
    if not text:
        return ''
    # Strip text-related positive trigger tokens (like 'typography') that can backfire in diffusion models
    text = re.sub(r',?\s*zero\s+typography\b', '', text, flags=re.IGNORECASE)
    low = text.lower()
    if 'clean raw photographic cinema frame' in low or 'clean borderless raw photographic cinema' in low:
        return text
    return (
        text + '\n\nClean raw photographic cinema frame, unobstructed lower frame, '
        'pure live-action optics with soft natural bokeh background.'
    )


_D_BLOCK_RE = re.compile(r'<d>\s*\[Chinese\]\s*.*?</d>', re.IGNORECASE | re.DOTALL)
_BARE_CJK_QUOTE_RE = re.compile(r'["“「『][^"”」』\n]*[\u4e00-\u9fff][^"”」』\n]*["”」』]')
_CJK_SPAN_RE = re.compile(r'[\u4e00-\u9fff]+')


def _strip_cjk_outside_d_tags(text):
    """Ensure NO bare Chinese characters exist outside official <d>[Chinese] ... </d> tags."""
    placeholders = []

    def _hold(match):
        placeholders.append(match.group(0))
        return f'__H3_D_HOLD_{len(placeholders) - 1}__'

    masked = _D_BLOCK_RE.sub(_hold, text)
    masked = _BARE_CJK_QUOTE_RE.sub('', masked)
    masked = _CJK_SPAN_RE.sub('', masked)
    for idx, block in enumerate(placeholders):
        masked = masked.replace(f'__H3_D_HOLD_{idx}__', block)
    return re.sub(r'[ \t]{2,}', ' ', masked).strip()


def _ensure_picture_bindings(text, wf_mode='i2v', first_frame=None, char_info=None, has_scene_ref=False):
    """Guarantee <Picture 1> and <Picture 2> are explicitly anchored in subject_definitions AND retention_analysis when ref images are attached."""
    if wf_mode != 'ref2v' or not text:
        return text
    additions = []
    if first_frame and '<Picture 1>' not in text:
        if char_info:
            additions.append(
                f'<Subject 1> strictly preserves exact facial identity, youthful age, hairstyle, and wardrobe of '
                f'{char_info.get("name", "the character")} from <Picture 1>.'
            )
        else:
            additions.append('<Subject 1> strictly preserves the cinematic architectural composition and lighting from <Picture 1>.')
    need_p2 = bool(has_scene_ref and '<Picture 2>' not in text)
    if need_p2:
        additions.append(
            '<Subject 2> strictly preserves the exact physical environment, interior architecture, wall paneling, '
            'furniture, color palette, and dramatic ambient lighting from <Picture 2>.'
        )
    if additions:
        block = '\n'.join(additions)
        if 'subject_definitions:' in text:
            text = text.replace('subject_definitions:', f'subject_definitions:\n{block}', 1)
        else:
            text = f'subject_definitions:\n{block}\n\n{text}'
    if has_scene_ref and 'replace any plain studio background' not in text:
        ret_note = (
            '\n<Subject 2>: fully_preserved - the exact architectural room, dark/warm cinematic lighting, and backdrop '
            'from <Picture 2> completely replace any plain studio background of <Picture 1>, harmonizing rim light on <Subject 1>.'
        )
        if 'retention_analysis:' in text:
            text = text.replace('retention_analysis:', f'retention_analysis:{ret_note}', 1)
        elif 'detailed_description:' in text:
            text = text.replace('detailed_description:', f'retention_analysis:{ret_note}\n\ndetailed_description:', 1)
    return text


def _compile_h3_speech_and_bindings(h3_prompt, shot, wf_mode='i2v', first_frame=None, char_info=None, has_ref_audio=False, has_scene_ref=False):
    """Compile-time hard guardrail:
    1. Spoken shots ALWAYS use official <d>[Chinese] exact_line</d> with ZERO bare Chinese text outside <d>.
    2. Pure silent/ambient B-roll shots have ZERO Chinese chars & ZERO spoken words (preventing gibberish & double captions).
    3. <Picture 1>/<Picture 2> bindings are guaranteed when ref images are attached.
    """
    text = (h3_prompt or '').strip()
    if not text or not isinstance(shot, dict):
        return text
    dialogue = (shot.get('dialogue') or '').strip()
    narration = '' if dialogue else (shot.get('narration') or '').strip()
    is_broll = str(shot.get('sceneId') or '').lower().startswith(('broll_', 'concept_', 'vision_'))
    is_native_inner = (
        shot.get('voiceType') == 'inner'
        and (not is_broll)
        and bool(shot.get('nativeInnerAudio'))
    )
    spoken = dialogue or (narration if is_native_inner else '')

    if not spoken:
        # Pure silent / ambient B-roll: remove ALL speech tags and CJK text so H3 renders 100% pure cinema visuals
        cleaned = _D_BLOCK_RE.sub('', text)
        cleaned = _BARE_CJK_QUOTE_RE.sub('', cleaned)
        cleaned = _CJK_SPAN_RE.sub('', cleaned)
        cleaned = _ensure_picture_bindings(cleaned, wf_mode, first_frame, char_info, has_scene_ref)
        if 'zero spoken words' not in cleaned.lower():
            cleaned += (
                '\n\n[Ambient Cinema Rule] Pure silent visual cinematography: ZERO spoken words, '
                'ZERO human speech, ZERO voiceover. Clean borderless raw photographic cinema frame, '
                'zero typography, realistic environmental foley only.'
            )
        return cleaned

    # Spoken shot: convert bare Chinese quotes containing spoken core into <d>[Chinese] ... </d>
    spoken_clean = re.sub(r'[…\.]{2,}', '，', spoken).strip('， ') or spoken
    core = re.sub(r'[，。！？、；：“”"\'\s…\.-]+', '', spoken_clean)[:6]
    has_valid_d = False
    for m in _D_BLOCK_RE.finditer(text):
        inner_clean = re.sub(r'[，。！？、；：“”"\'\s…\.-]+', '', m.group(0))
        if not core or core in inner_clean:
            has_valid_d = True
            break
    if not has_valid_d:
        replaced_flag = [False]

        def _wrap_bare(match):
            raw_inner = match.group(0).strip(' "“”「」『』')
            if core and core in re.sub(r'[，。！？、；：“”"\'\s…\.-]+', '', raw_inner):
                replaced_flag[0] = True
                return f'<d>[Chinese] {spoken_clean}</d>'
            return ''

        text = _BARE_CJK_QUOTE_RE.sub(_wrap_bare, text)
        if not replaced_flag[0]:
            voice_tag = 'in the voice timbre of <Audio 1> ' if has_ref_audio else ''
            if dialogue:
                enforcement = (
                    f' <Subject 1> (S1) speaks immediately at 00:00.200 '
                    f'{voice_tag}with clear, natural Mandarin articulation and crisp lip sync: '
                    f'<d>[Chinese] {spoken_clean}</d> '
                )
            else:
                enforcement = (
                    f' <Subject 1> keeps lips gently closed while '
                    f'clear off-screen Mandarin inner monologue plays immediately at 00:00.200 {voice_tag}(S1): '
                    f'<d>[Chinese] {spoken_clean}</d> '
                )
            if 'overall_soundscape:' in text:
                text = text.replace('overall_soundscape:', f'{enforcement}\noverall_soundscape:', 1)
            else:
                text = f'{text}\n\n[Dialogue Enforcement]{enforcement}'
    text = _strip_cjk_outside_d_tags(text)
    return _ensure_picture_bindings(text, wf_mode, first_frame, char_info, has_scene_ref)


def compose_h3_prompt(shot, body, char_info=None, wf_mode='i2v', first_frame=None, allow_audio=True,
                      has_ref_audio=False, has_scene_ref=False, is_char_board=False, has_prev_tail_ref=False):
    """Build an Official MiniMax H3 6-section Ref2VA/I2VA prompt with optional <Audio 1> voice locking."""
    precompiled = (shot.get('h3Prompt') or '').strip() if isinstance(shot, dict) else ''
    if precompiled and allow_audio and (wf_mode == 'ref2v' or 'subject_definitions:' not in precompiled):
        synced = _sync_h3_audio_tags(precompiled, has_ref_audio=(has_ref_audio and wf_mode == 'ref2v'))
        guarded = _compile_h3_speech_and_bindings(
            synced, shot, wf_mode=wf_mode, first_frame=first_frame, char_info=char_info,
            has_ref_audio=(has_ref_audio and wf_mode == 'ref2v'), has_scene_ref=has_scene_ref,
        )
        if consistency_skills.skills_enabled() and wf_mode == 'ref2v':
            guarded = consistency_skills.enhance_h3_ref2v_prompt(
                guarded,
                wf_mode=wf_mode,
                has_char_ref=bool(char_info or (shot.get('characterId') if isinstance(shot, dict) else '')),
                is_char_board=is_char_board,
                has_scene_ref=has_scene_ref,
                scene_id=(shot.get('sceneId') or '') if isinstance(shot, dict) else '',
                scene_desc=(shot.get('scene') or '') if isinstance(shot, dict) else '',
                has_ref_audio=bool(has_ref_audio and (shot.get('dialogue') if isinstance(shot, dict) else '')),
                has_prev_tail_ref=has_prev_tail_ref,
            )
        return _ensure_no_text_rule(_sanitize_h3_character_traits(guarded, char_info))

    scene = (shot.get('scene') or '').strip()
    dialogue = (shot.get('dialogue') or '').strip() if allow_audio else ''
    clean_body = (body or '').strip()
    scene_prefix = f'Setting: {scene}. ' if scene else ''

    if dialogue:
        spoken = re.sub(r'[…\.]{2,}', '，', dialogue).strip('， ') or dialogue
        clean_body = _SPEECH_META_WORDS.sub('', clean_body).strip()
        speaker_label = '<Subject 1> (S1)' if (wf_mode == 'ref2v' and first_frame and char_info) else (
            f"{char_info['name']} (S1)" if char_info else 'The speaker (S1)'
        )
        voice_clause = (
            'speaking immediately in the vocal timbre referenced from <Audio 1> with crisp lip sync'
            if (has_ref_audio and wf_mode == 'ref2v')
            else 'speaking immediately in a clear, expressive Chinese voice with crisp lip sync'
        )
        speech_line = f'{speaker_label} {voice_clause} says, <d>[Chinese] {spoken}</d> After finishing the line, they close their lips naturally while maintaining strong dramatic presence.'
        soundscape = 'Realistic indoor room ambience matching the scene, crisp single speaker dialogue, natural movement foley.'
    else:
        speech_line = 'Silent cinematic acting beat: no one speaks any dialogue; expressions and body language carry the emotion while lips remain naturally closed.'
        soundscape = 'Quiet tense room ambience and subtle physical movement foley. Zero spoken words.'

    if wf_mode == 'ref2v' and first_frame and char_info:
        body_ref = clean_body.replace(char_info['name'], '<Subject 1>')
        if '<Subject 1>' not in body_ref:
            body_ref = '<Subject 1> ' + body_ref
        task_tag = '[reference generation + audio reference]' if (has_ref_audio and dialogue) else '[reference generation]'
        audio_def = (
            '\n<Audio 1> is the voice-timbre reference for <Subject 1> (S1), containing a spoken Chinese vocal layer.'
            if (has_ref_audio and dialogue) else ''
        )
        audio_ret = (
            '\n<Audio 1>: reference - its vocal timbre guides <Subject 1>\'s spoken Chinese dialogue without copying the original signal.'
            if (has_ref_audio and dialogue) else ''
        )
        traits = 'facial identity, hairstyle, glasses, and outfit' if _character_wears_glasses(char_info) else 'facial identity, hairstyle, clear uncovered eyes, and outfit'
        return (
            f'subject_definitions:\n'
            f'<Subject 1> is {char_info["name"]} from <Picture 1>, {char_info["appearance"]}{audio_def}\n\n'
            f'summary:\n'
            f'{task_tag} A high-tension dramatic short-drama sequence featuring <Subject 1> inside a live-action cinematic setting.\n\n'
            f'retention_analysis:\n'
            f'<Subject 1> (appears in [Shot 1]): fully_preserved - {traits} from <Picture 1> are retained while the original background is replaced by the target scene.{audio_ret}\n\n'
            f'detailed_description:\n'
            f'The target video uses a crisp prestige thriller short-drama style with kinetic camera movement, natural acting, and clean raw photographic cinema frame with unobstructed lower frame.\n'
            f'[Shot 1] {scene_prefix}{body_ref} {speech_line}\n\n'
            f'overall_soundscape:\n{soundscape}\n\n'
            f'non_diegetic_music:\nN/A'
        )
    char_note = (f"{char_info['name']}（{char_info['appearance']}）。"
                 if char_info and char_info['appearance'] not in clean_body else '')
    return (
        f'integrated_multimodal_description:\n'
        f'[Shot 1] Crisp cinematic short-drama live-action shot with kinetic camera motion and no visible text or logos. '
        f'{scene_prefix}{char_note}{clean_body} {speech_line}\n\n'
        f'overall_soundscape:\n{soundscape}\n\n'
        f'non_diegetic_music:\nN/A'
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
           *video_encoder_args('final', threads=2), '-c:a', 'aac',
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


def parse_shot2_timestamp(h3_prompt):
    """Extract the [Shot 2] cut timestamp in seconds from an H3 multi-shot prompt, if present."""
    if not isinstance(h3_prompt, str) or '[Shot 2]' not in h3_prompt:
        return None
    m = re.search(r'\[Shot\s*2\]\s*At\s*(\d+):(\d+(?:\.\d+)?)', h3_prompt, flags=re.IGNORECASE)
    if not m:
        return None
    return round(int(m.group(1)) * 60 + float(m.group(2)), 2)


def detect_speech_window(source, clip_duration, h3_prompt='', dialogue=''):
    """Locate the real spoken [start, end] window across the ENTIRE clip audio so subtitles stay synced to actual speech."""
    dur = max(0.6, float(clip_duration))
    speech_cap = max(0.6, dur - 0.08)
    speech_start = 0.12
    speech_end = speech_cap
    try:
        res = subprocess.run(
            [ffmpeg_bin(), '-nostdin', '-hide_banner', '-i', str(source),
             '-af', 'highpass=f=180,lowpass=f=3600,silencedetect=noise=-30dB:d=0.30', '-f', 'null', '-'],
            capture_output=True, text=True, timeout=12,
        )
        starts = [float(x) for x in re.findall(r'silence_start:\s*([0-9.]+)', res.stderr)]
        ends = [float(x) for x in re.findall(r'silence_end:\s*([0-9.]+)', res.stderr)]
        # Build non-silent speech intervals across the entire clip
        intervals = []
        cursor = 0.0
        for idx_s, s_start in enumerate(starts):
            if s_start > cursor + 0.08:
                intervals.append((cursor, min(speech_cap, s_start)))
            if idx_s < len(ends):
                cursor = max(cursor, ends[idx_s])
            else:
                cursor = speech_cap
        if cursor < speech_cap - 0.08:
            intervals.append((cursor, speech_cap))
        # Filter out tiny <0.12s click pops
        voiced = [(a, b) for a, b in intervals if (b - a) >= 0.12]
        if voiced:
            speech_start = round(max(0.08, voiced[0][0] - 0.08), 2)
            speech_end = round(min(speech_cap, voiced[-1][1] + 0.18), 2)
    except Exception:
        pass
    return round(speech_start, 2), round(max(speech_start + 0.50, speech_end), 2)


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
            [ffmpeg_bin(), '-nostdin', '-hide_banner', '-i', str(source),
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


def write_ass(path, cues, width, height, letterbox=False):
    base_size = round(height * (0.048 if letterbox else 0.053))
    inner_size = round(height * (0.046 if letterbox else 0.050))
    narr_size = round(height * (0.045 if letterbox else 0.048))
    # Inside the 13% bottom matte-black cinema letterbox bar, center subtitles cleanly at ~3.2% from bottom
    margin_v = round(height * (0.032 if letterbox else 0.049))
    font_name = fonts.resolve_cjk_font_name()
    template = f'''[Script Info]
ScriptType: v4.00+
PlayResX: {width}
PlayResY: {height}
WrapStyle: 0
[V4+ Styles]
Format: Name,Fontname,Fontsize,PrimaryColour,SecondaryColour,OutlineColour,BackColour,Bold,Italic,Underline,StrikeOut,ScaleX,ScaleY,Spacing,Angle,BorderStyle,Outline,Shadow,Alignment,MarginL,MarginR,MarginV,Encoding
Style: Dialogue,{font_name},{base_size},&H00FFFFFF,&H00FFFFFF,&H00000000,&H00000000,0,0,0,0,100,100,0,0,1,2.5,0,2,24,24,{margin_v},1
Style: Inner,{font_name},{inner_size},&H008CE6FF,&H008CE6FF,&H00000000,&H00000000,0,-1,0,0,100,100,0,0,1,2.4,0,2,24,24,{margin_v},1
Style: Narration,{font_name},{narr_size},&H00E2E8F0,&H00E2E8F0,&H00000000,&H00000000,0,0,0,0,100,100,0,0,1,2.2,0,2,24,24,{margin_v},1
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


def _cjk_units(text):
    return sum(0.55 if ord(ch) < 128 else 1.0 for ch in text)


def split_subtitle_cues(text, start, end, style='Dialogue', max_units=14.0):
    """Split a long subtitle into brisk short-drama phrase cards timed across [start, end]."""
    clean = (text or '').strip()
    if not clean:
        return []
    prefix = ''
    body = clean
    if style == 'Inner' and body.startswith('（内心）'):
        prefix = '（内心）'
        body = body[len(prefix):].strip()
    dur = max(0.4, float(end) - float(start))
    if _cjk_units(body) <= max_units + 2.0 or dur < 1.6:
        return [{'start': round(float(start), 2), 'end': round(float(end), 2), 'text': clean, 'style': style}]

    raw_parts = [p.strip() for p in re.split(r'(?<=[，。！？；：、…])', body) if p.strip()]
    chunks = []
    for part in raw_parts:
        if chunks and _cjk_units(chunks[-1] + part) <= max_units:
            chunks[-1] += part
        else:
            chunks.append(part)
    # Merge tiny trailing fragment (<=3 units) back into the previous chunk
    if len(chunks) > 1 and _cjk_units(chunks[-1]) <= 3.0 and _cjk_units(chunks[-2] + chunks[-1]) <= max_units + 4.0:
        tail = chunks.pop()
        chunks[-1] += tail
    if len(chunks) == 1:
        return [{'start': round(float(start), 2), 'end': round(float(end), 2), 'text': clean, 'style': style}]

    weights = [max(2.0, _cjk_units(c)) for c in chunks]
    total_w = sum(weights)
    cues, cursor = [], float(start)
    for idx, (chunk, w) in enumerate(zip(chunks, weights)):
        seg_end = float(end) if idx == len(chunks) - 1 else cursor + dur * (w / total_w)
        disp = f'{prefix}{chunk}' if (prefix and idx == 0) else chunk
        cues.append({'start': round(cursor, 2), 'end': round(max(cursor + 0.35, seg_end), 2), 'text': disp, 'style': style})
        cursor = seg_end
    return cues


def synthesize_voice_ref(text, wav_target, voice='yunxi', rate='+0%', pitch='+0Hz'):
    """Generate a clean 44.1kHz mono PCM WAV voice reference sample for MiniMax H3 ref_audios."""
    wav_target.parent.mkdir(parents=True, exist_ok=True)
    if wav_target.is_file() and wav_target.stat().st_size > 1000:
        return wav_target
    resolved = NARRATOR_VOICES.get(voice, voice) or NARRATOR_VOICES[DEFAULT_INNER_VOICE]
    mp3_part = wav_target.with_name(f'.{wav_target.stem}-{uuid.uuid4().hex[:8]}.mp3')
    wav_part = wav_target.with_name(f'.{wav_target.stem}-{uuid.uuid4().hex[:8]}.wav')
    try:
        import asyncio
        import edge_tts

        async def _run():
            await edge_tts.Communicate(text.strip(), voice=resolved, rate=rate, pitch=pitch).save(str(mp3_part))

        asyncio.run(_run())
        ffmpeg(
            '-y', '-i', str(mp3_part),
            '-af', 'silenceremove=start_periods=1:start_silence=0.05:start_threshold=-45dB,'
                   'areverse,silenceremove=start_periods=1:start_silence=0.05:start_threshold=-45dB,areverse',
            '-ar', '44100', '-ac', '1', '-c:a', 'pcm_s16le', str(wav_part),
        )
        wav_part.replace(wav_target)
        return wav_target
    finally:
        mp3_part.unlink(missing_ok=True)
        wav_part.unlink(missing_ok=True)


def synthesize_narration(text, target, tone='', voice='zh-CN-YunjianNeural', inner=False):
    """Synthesize Chinese voiceover (third-person narrator or first-person inner OS) with tight edge silence trim."""
    clean = (text or '').strip()
    if not clean:
        return None
    resolved_voice = NARRATOR_VOICES.get(voice, voice) if voice else (
        NARRATOR_VOICES[DEFAULT_INNER_VOICE] if inner else NARRATOR_VOICES[DEFAULT_NARRATOR_VOICE]
    )
    rate, pitch = _narration_prosody(tone, inner=inner)
    target.parent.mkdir(parents=True, exist_ok=True)
    raw_part = target.with_name(f'.{target.stem}-{uuid.uuid4().hex[:8]}.raw{target.suffix}')
    pending = target.with_name(f'.{target.stem}-{uuid.uuid4().hex[:8]}.part{target.suffix}')
    try:
        import asyncio
        import edge_tts

        async def _run():
            await edge_tts.Communicate(clean, voice=resolved_voice, rate=rate, pitch=pitch).save(str(raw_part))

        asyncio.run(_run())
        if raw_part.is_file() and raw_part.stat().st_size > 0:
            try:
                ffmpeg(
                    '-y', '-i', str(raw_part),
                    '-af', 'silenceremove=start_periods=1:start_silence=0.03:start_threshold=-42dB,'
                           'areverse,silenceremove=start_periods=1:start_silence=0.08:start_threshold=-42dB,areverse',
                    '-c:a', 'libmp3lame', '-q:a', '2', str(pending),
                )
            except Exception:
                shutil.copyfile(raw_part, pending)
            if pending.is_file() and pending.stat().st_size > 0:
                pending.replace(target)
                return target
    except Exception as exc:
        pending.unlink(missing_ok=True)
        if os.name != 'nt':
            print(f'[media] Edge-TTS unavailable on cloud ({exc}); falling back to subtitle-only without voiceover.', flush=True)
            return None
    finally:
        raw_part.unlink(missing_ok=True)
    if os.name != 'nt':
        return None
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
    except Exception as exc:
        print(f'[media] Local SpeechSynthesizer fallback failed ({exc}); falling back to subtitle-only.', flush=True)
        return None
    finally:
        wav_part.unlink(missing_ok=True)
        pending.unlink(missing_ok=True)
