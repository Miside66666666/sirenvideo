"""Multi-Backend Expressive Acting Speech Engine (v6.0 Decoupled Audio Pipeline).

Supported providers (configurable via env or request):
1. 'indextts2' (Default, 100% open-source self-hosted on cloud RTX 4090 via V6_STUDIO_URL):
   Decouples character voice timbre (existing *_voice.wav) from 8-dimensional acting emotions:
   [happy, angry, sad, afraid, disgusted, melancholic, surprised, calm] + emo_alpha + emo_text.
2. 'minimax_speech' (Optional commercial MiniMax Speech t2a_v2 API if MINIMAX_API_KEY is configured):
   Supports inline pause <#0.3#> and reaction tags (laughs)/(sighs)/(gasps) + emotion controls.
3. 'h3_native' (Legacy v5 end-to-end audio generated directly by MiniMax H3).

Includes SHA-256 content-addressable speech caching to avoid redundant synthesis.
"""
import base64
import hashlib
import json
import os
import re
import subprocess
import urllib.error
import urllib.request
from pathlib import Path

# 8D IndexTTS2 emotion order:
# [happy, angry, sad, afraid, disgusted, melancholic, surprised, calm]
EMO_NAMES = ('happy', 'angry', 'sad', 'afraid', 'disgusted', 'melancholic', 'surprised', 'calm')

DEFAULT_MINIMAX_VOICES = {
    'lin_feng': 'male-qn-qingse',
    'qin_shihuang': 'male-qn-jingying',
    'neumann': 'male-qn-badao',
    'taylor': 'male-qn-jingying',
    'major_general': 'male-qn-badao',
    'john_smith': 'male-qn-daxuesheng',
    'security_guard': 'male-qn-qingse',
    'male_reporter': 'male-qn-badao',
    'thin_reporter': 'male-qn-daxuesheng',
    'female_reporter': 'female-yujie',
    'eto_member': 'male-qn-jingying',
}


def tone_to_acting_profile(tone: str = '', text: str = ''):
    """Map Chinese director tone notes into 8D IndexTTS2 emo_vector, emo_alpha, and MiniMax emotion."""
    t = f'{tone or ""} {text or ""}'
    vec = [0.0, 0.0, 0.0, 0.0, 0.0, 0.0, 0.0, 0.35]  # default subtle calm
    alpha = 0.65
    mm_emo = 'calm'
    speed = 1.0

    if any(k in t for k in ('暴怒', '嘶吼', '怨毒', '愤怒', '咆哮', '歇斯底里', '怒', '破防', '抓ETO')):
        vec = [0.0, 0.92, 0.0, 0.10, 0.35, 0.0, 0.15, 0.0]
        alpha = 0.88
        mm_emo = 'angry'
        speed = 1.06
    elif any(k in t for k in ('恐惧', '颤抖', '结巴', '发抖', '吓', '慌', '卑微', '怕')):
        vec = [0.0, 0.0, 0.15, 0.90, 0.0, 0.10, 0.25, 0.0]
        alpha = 0.85
        mm_emo = 'fearful'
        speed = 0.94
    elif any(k in t for k in ('狂傲', '嚣张', '得意', '爽', '坏笑', '欠揍', '幽默', '俏皮', '嘲讽', '戏谑', '无良', '霸气')):
        vec = [0.55, 0.0, 0.0, 0.0, 0.30, 0.0, 0.10, 0.15]
        alpha = 0.78
        mm_emo = 'happy'
        speed = 1.04
    elif any(k in t for k in ('厌恶', '嫌弃', '冷蔑', '不屑', '阴阳怪气', '嘲笑')):
        vec = [0.15, 0.20, 0.0, 0.0, 0.80, 0.0, 0.0, 0.10]
        alpha = 0.78
        mm_emo = 'disgusted'
        speed = 1.02
    elif any(k in t for k in ('震惊', '惊愕', '惊讶', '恍然', '石化', '吃惊', '不可思议')):
        vec = [0.0, 0.0, 0.0, 0.20, 0.0, 0.0, 0.88, 0.0]
        alpha = 0.82
        mm_emo = 'surprised'
        speed = 1.05
    elif any(k in t for k in ('焦虑', '焦急', '担忧', '忧虑', '急切', '反驳', '凝重')):
        vec = [0.0, 0.25, 0.15, 0.45, 0.0, 0.35, 0.20, 0.0]
        alpha = 0.75
        mm_emo = 'fearful'
        speed = 1.05
    elif any(k in t for k in ('悲痛', '悲伤', '沉痛', '遗憾', '绝望悲凉', '叹息')):
        vec = [0.0, 0.0, 0.80, 0.0, 0.0, 0.45, 0.0, 0.0]
        alpha = 0.80
        mm_emo = 'sad'
        speed = 0.92
    elif any(k in t for k in ('帝王', '威严', '冷峻', '孤傲', '冰冷', '笃定', '平淡', '视死如归', '肃杀')):
        vec = [0.0, 0.15, 0.0, 0.0, 0.15, 0.20, 0.0, 0.72]
        alpha = 0.65
        mm_emo = 'calm'
        speed = 0.95

    return {
        'emoVector': vec,
        'emoAlpha': alpha,
        'emotion': mm_emo,
        'speed': speed,
    }


def _probe_duration(audio_path: Path) -> float:
    out = subprocess.check_output(
        ['ffprobe', '-v', 'error', '-show_entries', 'format=duration', '-of', 'default=noprint_wrappers=1:nokey=1', str(audio_path)],
        text=True,
    ).strip()
    return float(out or 0.0)


def _normalize_to_wav48k(src: Path, dst: Path):
    subprocess.run([
        'ffmpeg', '-y', '-i', str(src),
        '-af', 'highpass=f=75,loudnorm=I=-16:TP=-1.5:LRA=7',
        '-ar', '48000', '-ac', '1', '-c:a', 'pcm_s16le', str(dst),
    ], check=True, capture_output=True)


class SpeechEngine:
    def __init__(self, cache_dir: Path, v6_studio_url: str = None):
        self.cache_dir = Path(cache_dir)
        self.cache_dir.mkdir(parents=True, exist_ok=True)
        self.v6_studio_url = (v6_studio_url or os.getenv('V6_STUDIO_URL') or 'http://127.0.0.1:18200').rstrip('/')
        self.minimax_api_key = os.getenv('MINIMAX_API_KEY', '').strip()
        self.minimax_base = (os.getenv('MINIMAX_API_BASE') or 'https://api.minimaxi.com/v1').rstrip('/')
        self.minimax_model = os.getenv('MINIMAX_SPEECH_MODEL') or 'speech-02-hd'

    def health(self):
        status = {
            'v6StudioUrl': self.v6_studio_url,
            'indextts2Online': False,
            'minimaxConfigured': bool(self.minimax_api_key),
            'activeProvider': 'indextts2',
        }
        try:
            with urllib.request.urlopen(f'{self.v6_studio_url}/health', timeout=3) as resp:
                data = json.loads(resp.read().decode('utf-8'))
                status['indextts2Online'] = bool(data.get('indextts2'))
                status['cloudHealth'] = data
        except Exception:
            pass
        return status

    def _cache_key(self, provider, text, ref_audio, emo_vector, emo_alpha, emo_text, voice_id, emotion, speed):
        h = hashlib.sha256()
        ref_hash = ''
        if ref_audio and Path(ref_audio).is_file():
            ref_hash = hashlib.sha256(Path(ref_audio).read_bytes()).hexdigest()[:16]
        payload = json.dumps({
            'p': provider, 't': text, 'r': ref_hash, 'ev': emo_vector,
            'ea': emo_alpha, 'et': emo_text, 'vid': voice_id, 'em': emotion, 'sp': speed,
        }, sort_keys=True, ensure_ascii=False)
        h.update(payload.encode('utf-8'))
        return h.hexdigest()[:24]

    def synthesize(
        self,
        text: str,
        *,
        character_id: str = '',
        ref_audio: Path = None,
        tone: str = '',
        emo_vector=None,
        emo_alpha: float = None,
        emo_text: str = '',
        speed: float = None,
        provider: str = 'indextts2',
        out_path: Path = None,
    ):
        """Synthesize an expressive acting WAV file and return metadata + exact duration."""
        clean_text = (text or '').strip()
        if not clean_text:
            raise ValueError('台词文本不能为空。')

        profile = tone_to_acting_profile(tone, clean_text)
        ev = list(emo_vector) if (isinstance(emo_vector, (list, tuple)) and len(emo_vector) == 8) else profile['emoVector']
        ea = float(emo_alpha if emo_alpha is not None else profile['emoAlpha'])
        sp = float(speed if speed is not None else profile['speed'])
        mm_emo = profile['emotion']
        voice_id = DEFAULT_MINIMAX_VOICES.get(character_id, 'male-qn-qingse')

        key = self._cache_key(provider, clean_text, ref_audio, ev, ea, emo_text, voice_id, mm_emo, sp)
        cached = self.cache_dir / f'{provider}_{key}.wav'
        if cached.is_file() and cached.stat().st_size > 2000:
            final = Path(out_path) if out_path else cached
            if final != cached:
                final.parent.mkdir(parents=True, exist_ok=True)
                final.write_bytes(cached.read_bytes())
            return {
                'path': final,
                'duration': round(_probe_duration(final), 3),
                'provider': provider,
                'cached': True,
                'emoVector': ev,
                'emoAlpha': ea,
            }

        if provider == 'indextts2':
            raw_out = self.cache_dir / f'raw_{key}.wav'
            self._call_indextts2(clean_text, ref_audio, ev, ea, emo_text, sp, raw_out)
            _normalize_to_wav48k(raw_out, cached)
            raw_out.unlink(missing_ok=True)
        elif provider == 'minimax_speech':
            raw_out = self.cache_dir / f'raw_{key}.mp3'
            self._call_minimax_speech(clean_text, voice_id, mm_emo, sp, raw_out)
            _normalize_to_wav48k(raw_out, cached)
            raw_out.unlink(missing_ok=True)
        else:
            raise ValueError(f'Unsupported speech provider: {provider}')

        final = Path(out_path) if out_path else cached
        if final != cached:
            final.parent.mkdir(parents=True, exist_ok=True)
            final.write_bytes(cached.read_bytes())
        return {
            'path': final,
            'duration': round(_probe_duration(final), 3),
            'provider': provider,
            'cached': False,
            'emoVector': ev,
            'emoAlpha': ea,
        }

    def _call_indextts2(self, text, ref_audio, emo_vector, emo_alpha, emo_text, speed, out_wav: Path):
        if not ref_audio or not Path(ref_audio).is_file():
            raise ValueError('IndexTTS2 需要提供角色参考声纹文件 (ref_audio)。')
        # Strip MiniMax-specific tags if present so IndexTTS2 reads natural Chinese cleanly
        cleaned = re.sub(r'<#[\d.]+#>', '，', text)
        cleaned = re.sub(r'\((?:laughs|sighs|coughs|clears throat|gasps|sniffs|groans|yawns)\)', '', cleaned).strip()
        payload = {
            'text': cleaned,
            'ref_audio_b64': base64.b64encode(Path(ref_audio).read_bytes()).decode('ascii'),
            'ref_filename': Path(ref_audio).name,
            'emo_vector': emo_vector,
            'emo_alpha': emo_alpha,
            'emo_text': emo_text or '',
            'speed': speed,
        }
        req = urllib.request.Request(
            f'{self.v6_studio_url}/tts/synthesize',
            data=json.dumps(payload, ensure_ascii=False).encode('utf-8'),
            headers={'Content-Type': 'application/json'},
            method='POST',
        )
        try:
            with urllib.request.urlopen(req, timeout=240) as resp:
                data = json.loads(resp.read().decode('utf-8'))
        except urllib.error.HTTPError as e:
            detail = e.read().decode('utf-8', 'replace')
            raise RuntimeError(f'IndexTTS2 HTTP {e.code}: {detail[:800]}') from e
        if not data.get('audio_b64'):
            raise RuntimeError(f'IndexTTS2 返回异常: {data}')
        out_wav.write_bytes(base64.b64decode(data['audio_b64']))

    def _call_minimax_speech(self, text, voice_id, emotion, speed, out_mp3: Path):
        if not self.minimax_api_key:
            raise RuntimeError('未配置 MINIMAX_API_KEY，请在 .env 中配置或切换到开源 indextts2 引擎。')
        payload = {
            'model': self.minimax_model,
            'text': text,
            'stream': False,
            'voice_setting': {
                'voice_id': voice_id,
                'speed': round(float(speed), 2),
                'vol': 1.0,
                'pitch': 0,
                'emotion': emotion,
            },
            'audio_setting': {
                'sample_rate': 32000,
                'bitrate': 128000,
                'format': 'mp3',
                'channel': 1,
            },
        }
        req = urllib.request.Request(
            f'{self.minimax_base}/t2a_v2',
            data=json.dumps(payload, ensure_ascii=False).encode('utf-8'),
            headers={
                'Content-Type': 'application/json',
                'Authorization': f'Bearer {self.minimax_api_key}',
            },
            method='POST',
        )
        with urllib.request.urlopen(req, timeout=90) as resp:
            data = json.loads(resp.read().decode('utf-8'))
        hex_audio = (data.get('data') or {}).get('audio')
        if not hex_audio:
            raise RuntimeError(f'MiniMax Speech t2a_v2 返回失败: {data.get("base_resp") or data}')
        out_mp3.write_bytes(bytes.fromhex(hex_audio))
