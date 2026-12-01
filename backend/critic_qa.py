"""Tool-Augmented Multimodal Critic QA Engine + DeepSeek Attribution & HITL Decision Loop.

Perception Stack (zero dependency on expensive external MLLMs):
  1. Face Identity Similarity   : InsightFace (ArcFace buffalo_l) -> OpenCV Haar+Color/Gradient fallback
  2. Fixed Scene Consistency    : CLIP (open_clip / transformers) -> OpenCV Spatial Pyramid Lab+Edge fallback
  3. Dialogue ASR Completeness  : FunASR (Paraformer-ZH)          -> FFmpeg/NumPy VAD & Tail-Clipping fallback
  4. Speaker Voiceprint Drift   : CAM++ (ModelScope / FunASR SV)  -> Mel-Filterbank Cepstral (MFCC) fallback
  5. Motion Dynamics / Stiffness: OpenCV Dense Optical Flow (Farneback) + Inter-frame Luminance Diff (Native)

Quantitative JSON report is sent to DeepSeek (or deterministic fallback critic) for root-cause attribution
and targeted prompt/duration rewriting. Exceeding retry limit triggers Human-in-the-Loop (HITL) suspension.
"""
import importlib.util
import json
import math
import os
import re
import subprocess
import tempfile
import unicodedata
import wave
from datetime import datetime, timezone
from pathlib import Path
from threading import Lock

try:
    import cv2
except ImportError:  # pragma: no cover
    cv2 = None
try:
    import numpy as np
except ImportError:  # pragma: no cover
    np = None

import media

# Configurable QA thresholds (aligned with production v7 specifications)
DEFAULT_THRESHOLDS = {
    'face_similarity': float(os.environ.get('QA_FACE_MIN', '0.45')),
    'scene_similarity': float(os.environ.get('QA_SCENE_MIN', '0.55')),
    'asr_completeness': float(os.environ.get('QA_ASR_MIN', '0.72')),
    'asr_cer_max': float(os.environ.get('QA_CER_MAX', '0.10')),
    'voice_similarity': float(os.environ.get('QA_VOICE_MIN', '0.50')),
    'motion_dynamics': float(os.environ.get('QA_MOTION_MIN', '6.0')),
    'text_overlay': float(os.environ.get('QA_OCR_CONF', '0.60')),
}

MAX_CRITIC_RETRIES = int(os.environ.get('QA_MAX_RETRIES', '2'))


def _qa_device():
    return (os.environ.get('QA_DEVICE') or 'cpu').strip().lower() or 'cpu'


def _motion_max_threshold():
    raw = (os.environ.get('QA_MOTION_MAX') or '').strip()
    if not raw:
        return None
    try:
        return float(raw)
    except ValueError:
        return None


_MODEL_LOCK = Lock()
_CACHE = {
    'insightface': None,
    'insightface_loaded': False,
    'clip': None,
    'clip_loaded': False,
    'sensevoice': None,
    'sensevoice_loaded': False,
    'funasr': None,
    'funasr_loaded': False,
    'faster_whisper': None,
    'faster_whisper_loaded': False,
    'campp': None,
    'campp_loaded': False,
    'rapidocr': None,
    'rapidocr_loaded': False,
    'haar': None,
}


def _has_pkg(name):
    return importlib.util.find_spec(name) is not None


def engine_capabilities():
    """Return live availability status of all 6 deterministic perception tools."""
    has_if = _has_pkg('insightface')
    has_clip = _has_pkg('open_clip') or _has_pkg('transformers')
    has_funasr = _has_pkg('funasr')
    has_fw = _has_pkg('faster_whisper')
    has_ms = _has_pkg('modelscope')
    has_ocr = _has_pkg('rapidocr_onnxruntime')
    return {
        'face_similarity': {
            'label': '人脸相似度校验',
            'preferred': f'InsightFace (ArcFace, {_qa_device()})',
            'activeEngine': 'insightface' if has_if else 'opencv_face_fallback',
            'nativeInstalled': has_if,
            'threshold': DEFAULT_THRESHOLDS['face_similarity'],
            'rule': f'余弦相似度 < {DEFAULT_THRESHOLDS["face_similarity"]:.2f} 触发换脸预警',
        },
        'scene_similarity': {
            'label': '固定场景一致性',
            'preferred': f'CLIP (ViT-B-32, {_qa_device()})',
            'activeEngine': 'clip' if has_clip else 'opencv_scene_fallback',
            'nativeInstalled': has_clip,
            'threshold': DEFAULT_THRESHOLDS['scene_similarity'],
            'rule': f'场景相似度 < {DEFAULT_THRESHOLDS["scene_similarity"]:.2f} 触发跳景预警',
        },
        'asr_completeness': {
            'label': '台词完整性 / CER 与尾音检测',
            'preferred': f'SenseVoiceSmall / FunASR / Faster-Whisper ({_qa_device()})',
            'activeEngine': 'sensevoice' if has_funasr else ('faster_whisper' if has_fw else 'vad_energy_fallback'),
            'nativeInstalled': has_funasr or has_fw,
            'threshold': DEFAULT_THRESHOLDS['asr_completeness'],
            'cerMax': DEFAULT_THRESHOLDS['asr_cer_max'],
            'rule': f'CER > {DEFAULT_THRESHOLDS["asr_cer_max"]:.2f}（或召回 < {DEFAULT_THRESHOLDS["asr_completeness"]:.2f}）或末尾截断触发预警',
        },
        'voice_similarity': {
            'label': '角色声纹防漂移',
            'preferred': 'CAM++ Speaker Verification (CPU)',
            'activeEngine': 'campp' if (has_ms or has_funasr) else 'mfcc_spectral_fallback',
            'nativeInstalled': has_ms or has_funasr,
            'threshold': DEFAULT_THRESHOLDS['voice_similarity'],
            'rule': f'声纹相似度 < {DEFAULT_THRESHOLDS["voice_similarity"]:.2f} 触发音色漂移预警',
        },
        'motion_dynamics': {
            'label': '画面动态幅度（防站桩/防崩坏）',
            'preferred': 'OpenCV Farneback 光流 + 帧差分',
            'activeEngine': 'opencv_farneback',
            'nativeInstalled': True,
            'threshold': DEFAULT_THRESHOLDS['motion_dynamics'],
            'maxThreshold': _motion_max_threshold(),
            'rule': f'动态指数 < {DEFAULT_THRESHOLDS["motion_dynamics"]:.1f} 触发僵硬预警'
                    + (f'；> {_motion_max_threshold():.1f} 触发画面崩坏预警' if _motion_max_threshold() is not None else ''),
        },
        'text_overlay': {
            'label': '字幕污染检测（防多重字幕）',
            'preferred': 'RapidOCR (PP-OCR 全帧检测, CPU)',
            'activeEngine': 'rapidocr' if has_ocr else 'opencv_text_fallback',
            'nativeInstalled': has_ocr,
            'threshold': DEFAULT_THRESHOLDS['text_overlay'],
            'rule': f'连续 2 帧检出置信度 ≥ {DEFAULT_THRESHOLDS["text_overlay"]:.2f} 的中文文本框触发污染拦截',
        },
    }


def _imread_unicode(path):
    """Read image supporting Windows Unicode paths (e.g., Chinese directories)."""
    if cv2 is None or np is None:
        return None
    data = np.fromfile(str(path), dtype=np.uint8)
    if data.size == 0:
        return None
    return cv2.imdecode(data, cv2.IMREAD_COLOR)


def _sample_video_frames(video_path, count=6):
    """Uniformly sample RGB/BGR frames from video_path using OpenCV."""
    if cv2 is None:
        return []
    cap = cv2.VideoCapture(str(video_path))
    if not cap.isOpened():
        return []
    try:
        total = int(cap.get(cv2.CAP_PROP_FRAME_COUNT) or 0)
        frames = []
        if total > 0:
            indices = np.linspace(max(0, int(total * 0.08)), max(0, int(total * 0.92)), count, dtype=int)
            for idx in sorted(set(int(i) for i in indices)):
                cap.set(cv2.CAP_PROP_POS_FRAMES, idx)
                ok, frame = cap.read()
                if ok and frame is not None:
                    frames.append(frame)
        else:
            step = 0
            while len(frames) < count and step < 180:
                ok, frame = cap.read()
                if not ok:
                    break
                if step % 15 == 0:
                    frames.append(frame)
                step += 1
        return frames
    finally:
        cap.release()


def _cosine(a, b):
    na = float(np.linalg.norm(a))
    nb = float(np.linalg.norm(b))
    if na < 1e-8 or nb < 1e-8:
        return 0.0
    return float(np.dot(a, b) / (na * nb))


# ──────────────────────────────────────────────────────────────────────
# Tool 1: Face Identity Similarity (InsightFace -> OpenCV Haar Fallback)
# ──────────────────────────────────────────────────────────────────────
def _get_insightface():
    with _MODEL_LOCK:
        if _CACHE['insightface_loaded']:
            return _CACHE['insightface']
        _CACHE['insightface_loaded'] = True
        if not _has_pkg('insightface'):
            return None
        try:
            from insightface.app import FaceAnalysis
            use_cuda = _qa_device() == 'cuda'
            providers = ['CUDAExecutionProvider', 'CPUExecutionProvider'] if use_cuda else ['CPUExecutionProvider']
            app = FaceAnalysis(name='buffalo_l', providers=providers)
            app.prepare(ctx_id=0 if use_cuda else -1, det_size=(640, 640))
            _CACHE['insightface'] = app
        except Exception:
            _CACHE['insightface'] = None
        return _CACHE['insightface']


def _get_haar_cascade():
    with _MODEL_LOCK:
        if _CACHE['haar'] is None:
            cls = getattr(cv2, 'CascadeClassifier', None)
            data_mod = getattr(cv2, 'data', None)
            xml = Path(data_mod.haarcascades) / 'haarcascade_frontalface_default.xml' if data_mod else None
            if cls is not None and xml and xml.is_file():
                try:
                    c = cls(str(xml))
                    _CACHE['haar'] = c if not c.empty() else False
                except Exception:
                    _CACHE['haar'] = False
            else:
                _CACHE['haar'] = False
        return _CACHE['haar'] or None


def _crop_face_fallback(bgr):
    cascade = _get_haar_cascade()
    h, w = bgr.shape[:2]
    if cascade is not None:
        gray = cv2.cvtColor(bgr, cv2.COLOR_BGR2GRAY)
        faces = cascade.detectMultiScale(gray, scaleFactor=1.12, minNeighbors=4, minSize=(36, 36))
        if len(faces) > 0:
            x, y, fw, fh = max(faces, key=lambda r: r[2] * r[3])
            pad = int(min(fw, fh) * 0.12)
            x0, y0 = max(0, x - pad), max(0, y - pad)
            x1, y1 = min(w, x + fw + pad), min(h, y + fh + pad)
            return bgr[y0:y1, x0:x1], True
    # Fallback upper-center portrait crop if face detector misses profile angle
    y0, y1 = int(h * 0.08), int(h * 0.62)
    x0, x1 = int(w * 0.25), int(w * 0.75)
    return bgr[y0:y1, x0:x1], False


def _face_descriptor(bgr):
    """Lightweight deterministic face appearance vector (Lab color + Sobel gradient + central structure)."""
    patch = cv2.resize(bgr, (96, 96), interpolation=cv2.INTER_AREA)
    lab = cv2.cvtColor(patch, cv2.COLOR_BGR2LAB)
    h_l = cv2.calcHist([lab], [0], None, [16], [0, 256]).flatten()
    h_a = cv2.calcHist([lab], [1], None, [16], [0, 256]).flatten()
    h_b = cv2.calcHist([lab], [2], None, [16], [0, 256]).flatten()
    gray = cv2.cvtColor(patch, cv2.COLOR_BGR2GRAY).astype(np.float32) / 255.0
    gx = cv2.Sobel(gray, cv2.CV_32F, 1, 0, ksize=3)
    gy = cv2.Sobel(gray, cv2.CV_32F, 0, 1, ksize=3)
    mag, ang = cv2.cartToPolar(gx, gy, angleInDegrees=True)
    # 4x4 spatial grid of 8 orientation bins (compact HOG-style facial geometry)
    hog_parts = []
    cell = 24
    for r in range(4):
        for c in range(4):
            sub_m = mag[r * cell:(r + 1) * cell, c * cell:(c + 1) * cell]
            sub_a = ang[r * cell:(r + 1) * cell, c * cell:(c + 1) * cell]
            hist, _ = np.histogram(sub_a, bins=8, range=(0, 360), weights=sub_m)
            hog_parts.append(hist)
    hog = np.concatenate(hog_parts).astype(np.float32)
    hog /= (np.linalg.norm(hog) + 1e-6)
    color = np.concatenate([h_l, h_a, h_b]).astype(np.float32)
    color /= (np.linalg.norm(color) + 1e-6)
    return np.concatenate([hog * 0.65, color * 0.35])


def check_face_similarity(video_path, ref_image_path, threshold=None, frames=None):
    thr = DEFAULT_THRESHOLDS['face_similarity'] if threshold is None else float(threshold)
    if not ref_image_path or not Path(ref_image_path).is_file():
        return {
            'score': None, 'threshold': thr, 'passed': True, 'skipped': True,
            'engine': 'none', 'detail': '该镜头未绑定角色参考图，跳过人脸校验',
        }
    ref_img = _imread_unicode(ref_image_path)
    frames = frames if frames is not None else _sample_video_frames(video_path, count=6)
    if ref_img is None or not frames:
        return {
            'score': 0.0, 'threshold': thr, 'passed': False, 'skipped': False,
            'engine': 'error', 'detail': '无法读取参考图或视频帧',
        }

    app = _get_insightface()
    if app is not None:
        # For horizontal 4-zone turnaround character boards (left 1/4 close-up portrait + right 3/4 full-body views),
        # prefer the left close-up face zone so ArcFace always locks onto the highest-resolution front face.
        rh, rw = ref_img.shape[:2]
        ref_faces = app.get(ref_img[:, :int(rw * 0.42)]) if rw > rh * 1.3 else []
        if not ref_faces:
            ref_faces = app.get(ref_img)
        if ref_faces:
            ref_emb = max(ref_faces, key=lambda f: (f.bbox[2] - f.bbox[0]) * (f.bbox[3] - f.bbox[1])).normed_embedding
            sims = []
            for frame in frames:
                faces = app.get(frame)
                if faces:
                    best = max(_cosine(ref_emb, f.normed_embedding) for f in faces)
                    sims.append(best)
            if sims:
                score = round(float(max(sims) * 0.6 + np.mean(sims) * 0.4), 3)
                return {
                    'score': score, 'threshold': thr, 'passed': score >= thr, 'skipped': False,
                    'engine': 'insightface', 'detectedFrames': len(sims), 'totalFrames': len(frames),
                    'detail': f'InsightFace 检出 {len(sims)}/{len(frames)} 帧人脸，综合相似度 {score:.3f}',
                }
            return {
                'score': 0.0, 'threshold': thr, 'passed': False, 'skipped': False,
                'engine': 'insightface', 'detectedFrames': 0, 'totalFrames': len(frames),
                'detail': '视频抽帧中未检测到目标角色清晰正面人脸（可能背身/遮挡/换脸）',
            }

    # Lightweight deterministic OpenCV face + HOG/Lab fallback
    ref_crop, ref_det = _crop_face_fallback(ref_img)
    ref_vec = _face_descriptor(ref_crop)
    sims, det_count = [], 0
    for frame in frames:
        crop, det = _crop_face_fallback(frame)
        if det:
            det_count += 1
        sims.append(_cosine(ref_vec, _face_descriptor(crop)))
    # Rescale raw HOG+Lab cosine [0.25..0.95] cleanly into interpretable [0..1] similarity range
    raw_best = float(max(sims) * 0.55 + np.mean(sims) * 0.45)
    score = round(max(0.0, min(1.0, (raw_best - 0.18) / 0.72)), 3)
    return {
        'score': score, 'threshold': thr, 'passed': score >= thr, 'skipped': False,
        'engine': 'opencv_face_fallback', 'detectedFrames': det_count, 'totalFrames': len(frames),
        'detail': f'OpenCV 局部人脸特征比对（检出 {det_count}/{len(frames)} 帧，参考图检出={ref_det}），相似度 {score:.3f}',
    }


# ──────────────────────────────────────────────────────────────────────
# Tool 2: Scene Consistency (CLIP -> OpenCV Spatial-Pyramid Lab+Edge)
# ──────────────────────────────────────────────────────────────────────
def _get_clip():
    with _MODEL_LOCK:
        if _CACHE['clip_loaded']:
            return _CACHE['clip']
        _CACHE['clip_loaded'] = True
        if _has_pkg('open_clip'):
            try:
                import open_clip
                import torch
                device = 'cuda' if (_qa_device() == 'cuda' and torch.cuda.is_available()) else 'cpu'
                model, _, preprocess = open_clip.create_model_and_transforms('ViT-B-32', pretrained='laion2b_s34b_b79k', device=device)
                model.eval()
                _CACHE['clip'] = ('open_clip', model, preprocess, device)
            except Exception:
                _CACHE['clip'] = None
        return _CACHE['clip']


def _scene_descriptor(bgr):
    """Spatial-pyramid Lab color + edge layout descriptor for fixed background room matching."""
    img = cv2.resize(bgr, (192, 108), interpolation=cv2.INTER_AREA)
    lab = cv2.cvtColor(img, cv2.COLOR_BGR2LAB)
    feats = []
    # Global + 2x2 grid histograms (captures room wall/window/table geometry & lighting tone)
    regions = [lab, lab[:54, :96], lab[:54, 96:], lab[54:, :96], lab[54:, 96:]]
    for reg in regions:
        hl = cv2.calcHist([reg], [0], None, [12], [0, 256]).flatten()
        ha = cv2.calcHist([reg], [1], None, [12], [0, 256]).flatten()
        hb = cv2.calcHist([reg], [2], None, [12], [0, 256]).flatten()
        vec = np.concatenate([hl, ha, hb]).astype(np.float32)
        vec /= (np.linalg.norm(vec) + 1e-6)
        feats.append(vec)
    # Edge density map (8x6)
    gray = cv2.cvtColor(img, cv2.COLOR_BGR2GRAY)
    edges = cv2.Canny(gray, 60, 140).astype(np.float32) / 255.0
    small_edges = cv2.resize(edges, (8, 6), interpolation=cv2.INTER_AREA).flatten()
    small_edges /= (np.linalg.norm(small_edges) + 1e-6)
    feats.append(small_edges * 0.7)
    return np.concatenate(feats)


def check_scene_similarity(video_path, scene_image_path, threshold=None, frames=None):
    thr = DEFAULT_THRESHOLDS['scene_similarity'] if threshold is None else float(threshold)
    if not scene_image_path or not Path(scene_image_path).is_file():
        return {
            'score': None, 'threshold': thr, 'passed': True, 'skipped': True,
            'engine': 'none', 'detail': '该镜头未绑定固定场景空镜（scenes/{sceneId}.png），跳过场景校验',
        }
    ref_img = _imread_unicode(scene_image_path)
    frames = frames if frames is not None else _sample_video_frames(video_path, count=6)
    if ref_img is None or not frames:
        return {
            'score': 0.0, 'threshold': thr, 'passed': False, 'skipped': False,
            'engine': 'error', 'detail': '无法读取场景底图或视频帧',
        }

    clip_bundle = _get_clip()
    if clip_bundle is not None:
        try:
            import torch
            from PIL import Image
            _, model, preprocess, device = clip_bundle
            with torch.no_grad():
                ref_t = preprocess(Image.fromarray(cv2.cvtColor(ref_img, cv2.COLOR_BGR2RGB))).unsqueeze(0).to(device)
                ref_f = model.encode_image(ref_t)
                ref_f = ref_f / ref_f.norm(dim=-1, keepdim=True)
                sims = []
                for f in frames:
                    ft = preprocess(Image.fromarray(cv2.cvtColor(f, cv2.COLOR_BGR2RGB))).unsqueeze(0).to(device)
                    ff = model.encode_image(ft)
                    ff = ff / ff.norm(dim=-1, keepdim=True)
                    sims.append(float((ref_f @ ff.T).item()))
            score = round(float(np.mean(sims)), 3)
            return {
                'score': score, 'threshold': thr, 'passed': score >= thr, 'skipped': False,
                'engine': 'clip', 'detail': f'CLIP ViT-B-32 场景余弦相似度 {score:.3f}',
            }
        except Exception:
            pass

    ref_vec = _scene_descriptor(ref_img)
    sims = [_cosine(ref_vec, _scene_descriptor(f)) for f in frames]
    score = round(float(max(sims) * 0.45 + np.mean(sims) * 0.55), 3)
    return {
        'score': score, 'threshold': thr, 'passed': score >= thr, 'skipped': False,
        'engine': 'opencv_scene_fallback',
        'detail': f'OpenCV 空间金字塔 Lab+结构布局比对，场景相似度 {score:.3f}',
    }


# ──────────────────────────────────────────────────────────────────────
# Audio extraction helper for Tools 3 & 4
# ──────────────────────────────────────────────────────────────────────
def _extract_mono_16k_wav(src_path, out_wav):
    proc = subprocess.run(
        [
            media.ffmpeg_bin(), '-y', '-nostdin', '-loglevel', 'error',
            '-i', str(src_path), '-vn', '-ac', '1', '-ar', '16000', '-f', 'wav', str(out_wav),
        ],
        capture_output=True, text=True, check=False,
    )
    return proc.returncode == 0 and out_wav.is_file() and out_wav.stat().st_size > 1000


def _read_wav_float(wav_path):
    with wave.open(str(wav_path), 'rb') as wf:
        sr = wf.getframerate()
        n = wf.getnframes()
        raw = wf.readframes(n)
    samples = np.frombuffer(raw, dtype=np.int16).astype(np.float32) / 32768.0
    return samples, sr


# ──────────────────────────────────────────────────────────────────────
# Tool 3: Dialogue ASR Completeness / CER & Tail-Truncation Detection
# ──────────────────────────────────────────────────────────────────────
_CN_DIGITS = '零一二三四五六七八九'


def _int_to_cn(num: int) -> str:
    if num < 0:
        return '负' + _int_to_cn(-num)
    if num < 10:
        return _CN_DIGITS[num]
    if num < 20:
        return '十' + (_CN_DIGITS[num % 10] if num % 10 else '')
    if num < 100:
        tens, ones = divmod(num, 10)
        return _CN_DIGITS[tens] + '十' + (_CN_DIGITS[ones] if ones else '')
    if num < 1000:
        h, rem = divmod(num, 100)
        if rem == 0:
            return _CN_DIGITS[h] + '百'
        return _CN_DIGITS[h] + '百' + ('零' + _CN_DIGITS[rem] if rem < 10 else _int_to_cn(rem))
    if num < 10000:
        th, rem = divmod(num, 1000)
        if rem == 0:
            return _CN_DIGITS[th] + '千'
        return _CN_DIGITS[th] + '千' + ('零' + _int_to_cn(rem) if rem < 100 else _int_to_cn(rem))
    return ''.join(_CN_DIGITS[int(ch)] for ch in str(num))


def normalize_cn_text(text):
    """Normalize Chinese text for CER/recall: NFKC, Arabic numerals -> Chinese, strip punctuation/tags."""
    s = unicodedata.normalize('NFKC', str(text or ''))
    # Strip SenseVoice special tags like <|zh|><|NEUTRAL|><|Speech|><|woitn|>
    s = re.sub(r'<\|[^|>]+\|>', '', s)

    def _num_repl(m):
        raw = m.group(0)
        if len(raw) >= 2 and raw.startswith('0'):
            return ''.join(_CN_DIGITS[int(c)] for c in raw)
        if len(raw) == 4 and (raw.startswith('19') or raw.startswith('20')):
            return ''.join(_CN_DIGITS[int(c)] for c in raw)
        return _int_to_cn(int(raw))

    s = re.sub(r'\d+', _num_repl, s)
    return _clean_cn_chars(s).lower()


def char_error_rate(expected, recognized):
    """Levenshtein Character Error Rate (CER) on normalized Chinese text."""
    exp = normalize_cn_text(expected)
    rec = normalize_cn_text(recognized)
    if not exp:
        return 0.0
    if not rec:
        return 1.0
    m, n = len(exp), len(rec)
    prev = list(range(n + 1))
    for i in range(1, m + 1):
        cur = [i] + [0] * n
        ei = exp[i - 1]
        for j in range(1, n + 1):
            cost = 0 if ei == rec[j - 1] else 1
            cur[j] = min(prev[j] + 1, cur[j - 1] + 1, prev[j - 1] + cost)
        prev = cur
    return round(prev[n] / m, 4)


def _get_sensevoice():
    with _MODEL_LOCK:
        if _CACHE['sensevoice_loaded']:
            return _CACHE['sensevoice']
        _CACHE['sensevoice_loaded'] = True
        if not _has_pkg('funasr'):
            return None
        try:
            from funasr import AutoModel
            _CACHE['sensevoice'] = AutoModel(
                model='iic/SenseVoiceSmall',
                device=_qa_device(),
                disable_update=True,
            )
        except Exception:
            _CACHE['sensevoice'] = None
        return _CACHE['sensevoice']


def _get_funasr():
    with _MODEL_LOCK:
        if _CACHE['funasr_loaded']:
            return _CACHE['funasr']
        _CACHE['funasr_loaded'] = True
        if not _has_pkg('funasr'):
            return None
        try:
            from funasr import AutoModel
            _CACHE['funasr'] = AutoModel(model='paraformer-zh', device=_qa_device(), disable_update=True)
        except Exception:
            _CACHE['funasr'] = None
        return _CACHE['funasr']


def _clean_cn_chars(text):
    return re.sub(r'[\s，。！？、；：""\'\'「」『』（）(),.!?;:…—\-·]', '', str(text or ''))


def _char_recall(expected, recognized):
    exp = normalize_cn_text(expected)
    rec = normalize_cn_text(recognized)
    if not exp:
        return 1.0
    if not rec:
        return 0.0
    # LCS length / len(exp) for robust Chinese character recall
    m, n = len(exp), len(rec)
    dp = [0] * (n + 1)
    for i in range(1, m + 1):
        prev = 0
        for j in range(1, n + 1):
            cur = dp[j]
            if exp[i - 1] == rec[j - 1]:
                dp[j] = prev + 1
            else:
                dp[j] = max(dp[j], dp[j - 1])
            prev = cur
    return dp[n] / m


def _detect_tail_truncation(samples, sr):
    """Return (tail_truncated: bool, speech_seconds: float, active_ratio: float, tail_db: float)."""
    if samples.size < int(sr * 0.2):
        return False, 0.0, 0.0, -90.0
    win = max(1, int(sr * 0.05))
    hop = max(1, int(sr * 0.025))
    rms = []
    for start in range(0, samples.size - win + 1, hop):
        seg = samples[start:start + win]
        rms.append(float(np.sqrt(np.mean(seg * seg) + 1e-12)))
    rms_arr = np.array(rms, dtype=np.float32)
    peak = float(np.max(rms_arr)) if rms_arr.size else 0.0
    thr = max(0.012, peak * 0.14)
    active = rms_arr >= thr
    speech_sec = float(np.sum(active)) * (hop / sr)
    active_ratio = float(np.mean(active)) if active.size else 0.0
    # Check final 100ms RMS in dBFS: if voice is still loud right at EOF, likely truncated!
    tail_seg = samples[-int(sr * 0.10):]
    tail_rms = float(np.sqrt(np.mean(tail_seg * tail_seg) + 1e-12))
    tail_db = 20.0 * math.log10(max(tail_rms, 1e-6))
    tail_truncated = bool(peak > 0.03 and tail_rms > max(0.025, peak * 0.28) and tail_db > -24.0)
    return tail_truncated, round(speech_sec, 2), round(active_ratio, 3), round(tail_db, 1)


def _get_faster_whisper():
    with _MODEL_LOCK:
        if _CACHE['faster_whisper_loaded']:
            return _CACHE['faster_whisper']
        _CACHE['faster_whisper_loaded'] = True
        if not _has_pkg('faster_whisper'):
            return None
        try:
            from faster_whisper import WhisperModel
            fw_model_id = (os.environ.get('FASTER_WHISPER_MODEL') or '').strip() or 'base'
            _CACHE['faster_whisper'] = WhisperModel(fw_model_id, device='cpu', compute_type='int8')
        except Exception:
            _CACHE['faster_whisper'] = None
        return _CACHE['faster_whisper']


def _faster_whisper_passed(exp_clean, transcript, recall, cer, fw_thr, tail_trunc):
    """Tolerate mild Whisper-base homophones (面壁/面闭, 泰勒/太了) while strictly rejecting extra babble hallucinations."""
    if tail_trunc or recall < fw_thr:
        return False, ''
    exp_n = normalize_cn_text(exp_clean)
    hyp_n = normalize_cn_text(transcript)
    extra_ratio = len(hyp_n) / max(1, len(exp_n))
    if extra_ratio > 1.38 and (len(hyp_n) - len(exp_n)) >= 4:
        return False, f' · 检测到多余胡话幻觉（识别 {len(hyp_n)} 字 vs 原文 {len(exp_n)} 字）！'
    if cer > 0.42 and len(exp_n) >= 5:
        return False, f' · 语音字错率过高（CER={cer:.3f} > 0.42）！'
    return True, ''


def check_asr_completeness(video_path, expected_dialogue, threshold=None, wav_path=None):
    thr = DEFAULT_THRESHOLDS['asr_completeness'] if threshold is None else float(threshold)
    exp_clean = _clean_cn_chars(expected_dialogue)
    if not exp_clean:
        return {
            'score': None, 'threshold': thr, 'passed': True, 'skipped': True,
            'tailTruncated': False, 'transcript': '',
            'engine': 'none', 'detail': '该镜头无角色开口台词，跳过 ASR 漏字校验',
        }

    with tempfile.TemporaryDirectory() as tmp:
        local_wav = Path(wav_path) if (wav_path and Path(wav_path).is_file()) else (Path(tmp) / 'shot.wav')
        if not local_wav.is_file():
            if not _extract_mono_16k_wav(video_path, local_wav):
                return {
                    'score': 0.0, 'threshold': thr, 'passed': False, 'skipped': False,
                    'tailTruncated': False, 'transcript': '',
                    'engine': 'error', 'detail': '无法提取视频音轨（可能无声轨）',
                }
        samples, sr = _read_wav_float(local_wav)
        tail_trunc, speech_sec, active_ratio, tail_db = _detect_tail_truncation(samples, sr)

        cer_max = float(os.environ.get('QA_CER_MAX', str(DEFAULT_THRESHOLDS['asr_cer_max'])))

        sv_model = _get_sensevoice()
        if sv_model is not None:
            try:
                res = sv_model.generate(input=str(local_wav), language='zh', use_itn=False)
                raw_text = res[0].get('text', '') if isinstance(res, list) and res else ''
                transcript = re.sub(r'<\|[^|>]+\|>', '', raw_text).strip()
                recall = round(_char_recall(exp_clean, transcript), 3)
                cer = char_error_rate(exp_clean, transcript)
                passed = (cer <= cer_max) and (not tail_trunc)
                return {
                    'score': recall, 'cer': cer, 'cerThreshold': cer_max,
                    'threshold': thr, 'passed': passed, 'skipped': False,
                    'tailTruncated': tail_trunc, 'transcript': transcript,
                    'speechSeconds': speech_sec, 'tailDb': tail_db,
                    'engine': 'sensevoice',
                    'detail': f'SenseVoice CER={cer:.3f} (≤{cer_max:.2f}) · 召回 {recall:.3f}（识别：「{transcript[:28]}」）'
                              + (' · 检测到末尾尾音截断！' if tail_trunc else ''),
                }
            except Exception:
                pass

        asr_model = _get_funasr()
        if asr_model is not None:
            try:
                res = asr_model.generate(input=str(local_wav))
                transcript = res[0].get('text', '') if isinstance(res, list) and res else ''
                recall = round(_char_recall(exp_clean, transcript), 3)
                cer = char_error_rate(exp_clean, transcript)
                passed = (cer <= cer_max) and (not tail_trunc)
                return {
                    'score': recall, 'cer': cer, 'cerThreshold': cer_max,
                    'threshold': thr, 'passed': passed, 'skipped': False,
                    'tailTruncated': tail_trunc, 'transcript': transcript,
                    'speechSeconds': speech_sec, 'tailDb': tail_db,
                    'engine': 'funasr',
                    'detail': f'FunASR CER={cer:.3f} (≤{cer_max:.2f}) · 召回 {recall:.3f}（识别：「{transcript[:28]}」）'
                              + (' · 检测到末尾尾音截断！' if tail_trunc else ''),
                }
            except Exception:
                pass

        fw_model = _get_faster_whisper()
        if fw_model is not None:
            try:
                segs, _ = fw_model.transcribe(
                    samples, language='zh', beam_size=1, vad_filter=True,
                    initial_prompt='以下是普通话短剧对白。',
                )
                transcript = ''.join(s.text for s in segs).strip()
                recall = round(_char_recall(exp_clean, transcript), 3)
                cer = char_error_rate(exp_clean, transcript)
                # Whisper-base tolerates occasional homophones; reject extra babble hallucinations & high CER!
                fw_thr = min(thr, 0.50)
                passed, babble_note = _faster_whisper_passed(exp_clean, transcript, recall, cer, fw_thr, tail_trunc)
                return {
                    'score': recall, 'cer': cer, 'cerThreshold': cer_max,
                    'threshold': fw_thr, 'passed': passed, 'skipped': False,
                    'tailTruncated': tail_trunc, 'transcript': transcript,
                    'speechSeconds': speech_sec, 'tailDb': tail_db,
                    'engine': 'faster_whisper',
                    'detail': f'Faster-Whisper 中文识别召回 {recall:.3f} / CER={cer:.3f}（识别：「{transcript[:28]}」）'
                              + babble_note
                              + (' · 检测到末尾尾音截断！' if tail_trunc else ''),
                }
            except Exception:
                pass

        # Lightweight acoustic VAD speech-budget & tail-clipping verification fallback
        expected_min_sec = max(0.8, len(exp_clean) * 0.14)
        coverage = min(1.0, speech_sec / expected_min_sec) if expected_min_sec > 0 else 1.0
        score = round(max(0.0, coverage - (0.28 if tail_trunc else 0.0)), 3)
        passed = (score >= thr) and (not tail_trunc)
        return {
            'score': score, 'threshold': thr, 'passed': passed, 'skipped': False,
            'tailTruncated': tail_trunc, 'transcript': '',
            'speechSeconds': speech_sec, 'tailDb': tail_db,
            'engine': 'vad_energy_fallback',
            'detail': f'VAD 语音窗 {speech_sec:.2f}s（目标 {len(exp_clean)} 字≈{expected_min_sec:.1f}s，尾帧电平 {tail_db:.1f}dB）'
                      + (' · 检测到末尾高能截断！' if tail_trunc else ''),
        }


# ──────────────────────────────────────────────────────────────────────
# Tool 4: Speaker Voiceprint Consistency (CAM++ -> Spectral MFCC Fallback)
# ──────────────────────────────────────────────────────────────────────
def _mfcc_voiceprint(samples, sr=16000, n_mels=26, n_ceps=16):
    """Compute a deterministic log-Mel cepstral speaker embedding on active voiced frames."""
    if samples.size < int(sr * 0.25):
        return None
    frame_len = 512
    hop = 256
    hamming = np.hamming(frame_len).astype(np.float32)
    # Build triangular Mel filterbank (120Hz..7200Hz human vocal band)
    n_fft = frame_len // 2 + 1
    def hz2mel(hz): return 2595.0 * np.log10(1.0 + hz / 700.0)
    def mel2hz(m): return 700.0 * (10.0 ** (m / 2595.0) - 1.0)
    mels = np.linspace(hz2mel(120.0), hz2mel(7200.0), n_mels + 2)
    bins = np.floor((frame_len + 1) * mel2hz(mels) / sr).astype(int)
    fbank = np.zeros((n_mels, n_fft), dtype=np.float32)
    for m in range(1, n_mels + 1):
        l, c, r = bins[m - 1], bins[m], bins[m + 1]
        for k in range(max(0, l), min(n_fft, c)):
            fbank[m - 1, k] = (k - l) / max(1, c - l)
        for k in range(max(0, c), min(n_fft, r)):
            fbank[m - 1, k] = (r - k) / max(1, r - c)

    frames = []
    energies = []
    for start in range(0, samples.size - frame_len + 1, hop):
        seg = samples[start:start + frame_len]
        e = float(np.sqrt(np.mean(seg * seg) + 1e-12))
        energies.append(e)
        frames.append(seg * hamming)
    if not frames:
        return None
    e_arr = np.array(energies)
    thr = max(0.012, float(np.max(e_arr)) * 0.16)
    voiced = [f for f, e in zip(frames, energies) if e >= thr]
    if len(voiced) < 4:
        return None
    mat = np.stack(voiced, axis=0)
    power = (np.abs(np.fft.rfft(mat, axis=1)) ** 2) / frame_len
    mel_e = np.log(np.maximum(power @ fbank.T, 1e-10))
    # DCT-II for cepstral coefficients
    k_idx = np.arange(n_ceps)[:, None]
    n_idx = np.arange(n_mels)[None, :]
    dct = np.cos(np.pi * k_idx * (2 * n_idx + 1) / (2 * n_mels)).astype(np.float32)
    ceps = mel_e @ dct.T
    # Drop C0 (overall loudness), keep C1..C15 mean + std for timbre signature
    ceps = ceps[:, 1:]
    feat = np.concatenate([np.mean(ceps, axis=0), np.std(ceps, axis=0) * 0.5])
    return feat


def check_voice_similarity(video_path, voice_ref_path, threshold=None, wav_path=None):
    thr = DEFAULT_THRESHOLDS['voice_similarity'] if threshold is None else float(threshold)
    if not voice_ref_path or not Path(voice_ref_path).is_file():
        return {
            'score': None, 'threshold': thr, 'passed': True, 'skipped': True,
            'engine': 'none', 'detail': '该镜头无绑定演戏声纹母带（*_voice.wav），跳过声纹校验',
        }
    with tempfile.TemporaryDirectory() as tmp:
        shot_wav = Path(wav_path) if (wav_path and Path(wav_path).is_file()) else (Path(tmp) / 'shot.wav')
        ref_wav = Path(tmp) / 'ref.wav'
        if not shot_wav.is_file() and not _extract_mono_16k_wav(video_path, shot_wav):
            return {
                'score': 0.0, 'threshold': thr, 'passed': False, 'skipped': False,
                'engine': 'error', 'detail': '无法提取镜头音轨',
            }
        if not _extract_mono_16k_wav(voice_ref_path, ref_wav):
            return {
                'score': None, 'threshold': thr, 'passed': True, 'skipped': True,
                'engine': 'error', 'detail': '无法读取参考声纹 WAV',
            }

        # Native CAM++ via ModelScope if available
        if _has_pkg('modelscope'):
            try:
                with _MODEL_LOCK:
                    if not _CACHE['campp_loaded']:
                        _CACHE['campp_loaded'] = True
                        from modelscope.pipelines import pipeline
                        _CACHE['campp'] = pipeline(
                            task='speaker-verification',
                            model='iic/speech_campplus_sv_zh-cn_16k-common',
                        )
                if _CACHE['campp'] is not None:
                    out = _CACHE['campp']([str(ref_wav), str(shot_wav)])
                    score = round(float(out.get('score', 0.0)), 3)
                    return {
                        'score': score, 'threshold': thr, 'passed': score >= thr, 'skipped': False,
                        'engine': 'campp', 'detail': f'CAM++ 声纹余弦相似度 {score:.3f}',
                    }
            except Exception:
                pass

        # Lightweight deterministic MFCC spectral timbre fallback
        s_shot, sr1 = _read_wav_float(shot_wav)
        s_ref, sr2 = _read_wav_float(ref_wav)
        v_shot = _mfcc_voiceprint(s_shot, sr1)
        v_ref = _mfcc_voiceprint(s_ref, sr2)
        if v_shot is None or v_ref is None:
            return {
                'score': 0.0, 'threshold': thr, 'passed': False, 'skipped': False,
                'engine': 'mfcc_spectral_fallback', 'detail': '镜头音轨中未检测到足够长度的人声片段',
            }
        raw = _cosine(v_ref, v_shot)
        score = round(max(0.0, min(1.0, (raw + 0.1) / 1.1)), 3)
        return {
            'score': score, 'threshold': thr, 'passed': score >= thr, 'skipped': False,
            'engine': 'mfcc_spectral_fallback',
            'detail': f'Mel 倒谱声纹比对（有效人声帧对比 {Path(voice_ref_path).name}），相似度 {score:.3f}',
        }


# ──────────────────────────────────────────────────────────────────────
# Tool 5: OpenCV Dense Optical Flow & Inter-frame Diff (Native!)
# ──────────────────────────────────────────────────────────────────────
def check_motion_dynamics(video_path, threshold=None, frames=None):
    thr = DEFAULT_THRESHOLDS['motion_dynamics'] if threshold is None else float(threshold)
    frames = frames if frames is not None else _sample_video_frames(video_path, count=8)
    if len(frames) < 2:
        return {
            'score': 0.0, 'threshold': thr, 'passed': False, 'skipped': False,
            'engine': 'opencv_farneback', 'detail': '视频帧数不足，无法计算动态幅度',
        }
    grays = [cv2.resize(cv2.cvtColor(f, cv2.COLOR_BGR2GRAY), (320, 180)) for f in frames]
    diffs, flows = [], []
    for a, b in zip(grays[:-1], grays[1:]):
        diffs.append(float(np.mean(cv2.absdiff(a, b))))
        flow = cv2.calcOpticalFlowFarneback(a, b, None, 0.5, 2, 13, 2, 5, 1.1, 0)
        mag, _ = cv2.cartToPolar(flow[..., 0], flow[..., 1])
        flows.append(float(np.mean(mag)))
    frame_diff = round(float(np.mean(diffs)), 2)
    flow_mag = round(float(np.mean(flows)), 2)
    # Composite dynamic index aligned with our earlier 12.34 -> 23.17 benchmark scale
    score = round(frame_diff * 0.72 + flow_mag * 2.4, 2)
    max_thr = _motion_max_threshold()
    too_low = score < thr
    too_high = (max_thr is not None) and (score > max_thr)
    passed = (not too_low) and (not too_high)
    note = ''
    if too_high:
        note = f' · 超过上限 {max_thr:.1f}（疑似画面崩坏或剧烈抖动）'
    return {
        'score': score, 'threshold': thr, 'maxThreshold': max_thr,
        'passed': passed, 'skipped': False,
        'frameDiff': frame_diff, 'opticalFlow': flow_mag,
        'engine': 'opencv_farneback',
        'detail': f'OpenCV 光流均值 {flow_mag:.2f}px · 帧间差分 {frame_diff:.2f} · 综合动态指数 {score:.2f}{note}',
    }


# ──────────────────────────────────────────────────────────────────────
# Tool 6: Full-Frame Burned-In Subtitle / Text Overlay Detection (OCR)
# ──────────────────────────────────────────────────────────────────────
_CJK_CHAR_RE = re.compile(r'[\u4e00-\u9fff]')


def _get_rapidocr():
    with _MODEL_LOCK:
        if _CACHE['rapidocr_loaded']:
            return _CACHE['rapidocr']
        _CACHE['rapidocr_loaded'] = True
        if not _has_pkg('rapidocr_onnxruntime'):
            return None
        try:
            from rapidocr_onnxruntime import RapidOCR
            _CACHE['rapidocr'] = RapidOCR()
        except Exception:
            _CACHE['rapidocr'] = None
        return _CACHE['rapidocr']


def _sample_frames_by_interval(video_path, interval_sec=0.5, max_frames=30):
    cap = cv2.VideoCapture(str(video_path))
    if not cap.isOpened():
        return []
    try:
        fps = float(cap.get(cv2.CAP_PROP_FPS) or 24.0)
        if fps <= 0:
            fps = 24.0
        total = int(cap.get(cv2.CAP_PROP_FRAME_COUNT) or 0)
        step = max(1, int(round(fps * interval_sec)))
        sampled = []
        idx = 0
        while idx < max(total, 1) and len(sampled) < max_frames:
            cap.set(cv2.CAP_PROP_POS_FRAMES, idx)
            ok, frame = cap.read()
            if not ok or frame is None:
                break
            sampled.append((round(idx / fps, 2), frame))
            idx += step
        return sampled
    finally:
        cap.release()


def _opencv_subtitle_boxes_fallback(frame):
    """Lightweight deterministic fallback when RapidOCR is not installed:
    detects crisp bright horizontal caption clusters (high luminance + dense vertical stroke edges).
    """
    h, w = frame.shape[:2]
    gray = cv2.cvtColor(frame, cv2.COLOR_BGR2GRAY)
    bright = (gray > 215).astype(np.uint8) * 255
    gx = cv2.Sobel(gray, cv2.CV_16S, 1, 0, ksize=3)
    abs_gx = cv2.convertScaleAbs(gx)
    # Text strokes are bright pixels adjacent to strong horizontal intensity transitions
    stroke = cv2.bitwise_and(bright, (abs_gx > 45).astype(np.uint8) * 255)
    # Dilate horizontally to group characters into a caption line box
    kx = max(12, int(w * 0.025))
    ky = max(4, int(h * 0.010))
    kernel = cv2.getStructuringElement(cv2.MORPH_RECT, (kx, ky))
    merged = cv2.dilate(stroke, kernel, iterations=1)
    contours, _ = cv2.findContours(merged, cv2.RETR_EXTERNAL, cv2.CHAIN_APPROX_SIMPLE)
    boxes = []
    for cnt in contours:
        x, y, bw, bh = cv2.boundingRect(cnt)
        if bw < w * 0.14 or bh < max(10, h * 0.022) or bh > h * 0.16:
            continue
        aspect = bw / max(1.0, float(bh))
        if aspect < 2.4:
            continue
        roi_stroke = stroke[y:y + bh, x:x + bw]
        roi_bright = bright[y:y + bh, x:x + bw]
        stroke_density = float(np.mean(roi_stroke > 0))
        bright_ratio = float(np.mean(roi_bright > 0))
        # Caption text has crisp strokes (3%-35% density) and is NOT a solid white wall (<65% bright)
        if 0.03 <= stroke_density <= 0.38 and 0.06 <= bright_ratio <= 0.65:
            boxes.append({
                'box': [int(x), int(y), int(x + bw), int(y + bh)],
                'text': '<caption_stroke_cluster>',
                'conf': round(min(0.95, 0.65 + stroke_density), 3),
            })
    return boxes


def check_text_overlay(video_path, threshold=None, interval_sec=0.5, ocr_fn=None):
    """Detect burned-in Chinese subtitles anywhere in the frame (must persist >=2 consecutive 0.5s frames)."""
    conf_thr = DEFAULT_THRESHOLDS['text_overlay'] if threshold is None else float(threshold)
    sampled = _sample_frames_by_interval(video_path, interval_sec=interval_sec)
    if not sampled:
        return {
            'score': 1.0, 'threshold': conf_thr, 'passed': True, 'skipped': True,
            'hits': [], 'coverage': 0.0, 'engine': 'none', 'detail': '无法抽帧，跳过字幕污染检测',
        }

    ocr_engine = None
    engine_name = 'rapidocr'
    if ocr_fn is None:
        ocr_engine = _get_rapidocr()
        if ocr_engine is None:
            engine_name = 'opencv_text_fallback'
    else:
        engine_name = 'custom_ocr'

    frame_hits = []
    for t_sec, frame in sampled:
        matched = []
        if ocr_fn is not None:
            raw_res = ocr_fn(frame) or []
            for item in raw_res:
                text = str(item.get('text') or '')
                conf = float(item.get('conf') or 0.0)
                if conf >= conf_thr and len(_CJK_CHAR_RE.findall(text)) >= 2:
                    matched.append({'t': t_sec, 'box': item.get('box') or [0, 0, 0, 0], 'text': text, 'conf': round(conf, 3)})
        elif ocr_engine is not None:
            try:
                res, _ = ocr_engine(frame)
            except Exception:
                res = None
            for entry in (res or []):
                if not isinstance(entry, (list, tuple)) or len(entry) < 3:
                    continue
                pts, text, conf = entry[0], str(entry[1] or ''), float(entry[2] or 0.0)
                if conf >= conf_thr and len(_CJK_CHAR_RE.findall(text)) >= 2:
                    xs = [p[0] for p in pts]
                    ys = [p[1] for p in pts]
                    box = [int(min(xs)), int(min(ys)), int(max(xs)), int(max(ys))]
                    matched.append({'t': t_sec, 'box': box, 'text': text, 'conf': round(conf, 3)})
        else:
            for item in _opencv_subtitle_boxes_fallback(frame):
                if item['conf'] >= conf_thr:
                    matched.append({'t': t_sec, **item})
        frame_hits.append(matched)

    # Require persistence across >=2 consecutive sampled frames to filter transient noise
    persistent_hits = []
    persistent_frames = 0
    for idx in range(len(frame_hits)):
        if not frame_hits[idx]:
            continue
        has_neighbor = (idx > 0 and bool(frame_hits[idx - 1])) or (idx + 1 < len(frame_hits) and bool(frame_hits[idx + 1]))
        if has_neighbor:
            persistent_frames += 1
            persistent_hits.extend(frame_hits[idx])

    coverage = round(persistent_frames / max(1, len(sampled)), 3)
    passed = len(persistent_hits) == 0
    sample_txt = persistent_hits[0]['text'][:18] if persistent_hits else ''
    return {
        'score': 1.0 if passed else 0.0,
        'threshold': conf_thr,
        'passed': passed,
        'skipped': False,
        'hits': persistent_hits[:40],
        'coverage': coverage,
        'engine': engine_name,
        'detail': (
            f'全帧扫描 {len(sampled)} 帧无硬字幕污染（{engine_name}）'
            if passed else
            f'连续帧检出 {len(persistent_hits)} 处疑似硬字幕（覆盖 {int(coverage * 100)}%，示例：「{sample_txt}」）'
        ),
    }


# ──────────────────────────────────────────────────────────────────────
# Full 5-Tool Shot Inspection
# ──────────────────────────────────────────────────────────────────────
def inspect_shot(video_path, shot=None, ref_image=None, scene_image=None, voice_ref=None, thresholds=None):
    """Run all 5 deterministic perception checks on a single rendered shot MP4."""
    shot = shot or {}
    thrs = {**DEFAULT_THRESHOLDS, **(thresholds or {})}
    video_path = Path(video_path)
    frames = _sample_video_frames(video_path, count=8)
    dialogue = (shot.get('dialogue') or '').strip()
    is_broll = str(shot.get('sceneId') or '').lower().startswith(('broll_', 'concept_', 'vision_'))
    is_native_inner = (shot.get('voiceType') == 'inner') and (not is_broll) and bool(shot.get('nativeInnerAudio'))
    expected_speech = dialogue or ((shot.get('narration') or '').strip() if is_native_inner else '')

    with tempfile.TemporaryDirectory() as tmp:
        wav = Path(tmp) / 'shot16k.wav'
        has_wav = _extract_mono_16k_wav(video_path, wav)
        wav_arg = wav if has_wav else None

        checks = {
            'face_similarity': check_face_similarity(video_path, ref_image, thrs['face_similarity'], frames=frames),
            'scene_similarity': check_scene_similarity(video_path, scene_image, thrs['scene_similarity'], frames=frames),
            'asr_completeness': check_asr_completeness(video_path, expected_speech, thrs['asr_completeness'], wav_path=wav_arg),
            'voice_similarity': check_voice_similarity(
                video_path,
                voice_ref if expected_speech else None,
                thrs['voice_similarity'],
                wav_path=wav_arg,
            ),
            'motion_dynamics': check_motion_dynamics(video_path, thrs['motion_dynamics'], frames=frames),
            'text_overlay': check_text_overlay(video_path, thrs['text_overlay']),
        }

    failed = [name for name, res in checks.items() if not res.get('passed', True)]
    # Compute normalized 0..100 overall health score across non-skipped checks
    norm_scores = []
    for name, res in checks.items():
        if res.get('skipped') or res.get('score') is None:
            continue
        if name == 'motion_dynamics':
            norm_scores.append(min(1.0, float(res['score']) / max(1.0, thrs['motion_dynamics'] * 2.2)))
        else:
            norm_scores.append(max(0.0, min(1.0, float(res['score']))))
    overall = round((sum(norm_scores) / len(norm_scores)) * 100) if norm_scores else 100

    return {
        'shotIndex': shot.get('index'),
        'videoName': video_path.name,
        'passed': len(failed) == 0,
        'overallScore': overall,
        'failedChecks': failed,
        'checks': checks,
        'checkedAt': datetime.now(timezone.utc).isoformat(),
    }


# ──────────────────────────────────────────────────────────────────────
# DeepSeek Attribution & Prompt Rewriter (with Deterministic Fallback)
# ──────────────────────────────────────────────────────────────────────
def _rule_attribution(report, shot):
    """Deterministic fallback critic attribution when no DeepSeek API key is available."""
    failed = report.get('failedChecks') or []
    checks = report.get('checks') or {}
    prompt = (shot.get('prompt') or '').strip()
    h3 = (shot.get('h3Prompt') or '').strip()
    dur = int(shot.get('duration') or media.SHOT_SECONDS)

    causes = []
    revised_prompt = prompt
    revised_h3 = h3
    suggested_dur = dur
    action = 'rewrite_prompt'

    if 'face_similarity' in failed:
        sc = checks['face_similarity'].get('score')
        causes.append(f'人脸相似度偏低（{sc} < {checks["face_similarity"]["threshold"]}），镜头景别过远或人物侧脸遮挡导致面部特征漂移')
        if '近景' not in revised_prompt and '特写' not in revised_prompt:
            revised_prompt = '正面中近景镜头，面部光线清晰无遮挡。' + revised_prompt
        if revised_h3 and 'clear unobstructed front-three-quarter facial close-up' not in revised_h3:
            revised_h3 += '\n[Critic Fix] Keep <Subject 1> in a clear, well-lit medium close-up with unobstructed facial features matching <Picture 1>.'

    if 'scene_similarity' in failed:
        sc = checks['scene_similarity'].get('score')
        causes.append(f'固定场景一致性不足（{sc} < {checks["scene_similarity"]["threshold"]}），背景陈设或色温偏离固定空镜')
        if revised_h3 and 'strictly preserve background architecture from <Picture 2>' not in revised_h3:
            revised_h3 += '\n[Critic Fix] Strictly preserve background architecture, furniture, and lighting color temperature from <Picture 2>.'

    if 'asr_completeness' in failed:
        trunc = checks['asr_completeness'].get('tailTruncated')
        causes.append('检测到台词末尾截断或有效人声覆盖不足，当前单镜时长偏紧' if trunc else '台词人声召回不足，可能未在 [Shot 1] 及时开口')
        if dur < media.MAX_SHOT_SECONDS:
            suggested_dur = min(media.MAX_SHOT_SECONDS, dur + 1)
            action = 'increase_duration'
        if revised_h3 and 'begins speaking immediately at 00:00.200' not in revised_h3:
            revised_h3 += '\n[Critic Fix] Speaker begins speaking immediately at 00:00.200 with clear articulation and finishes 0.5s before clip end.'

    if 'voice_similarity' in failed:
        sc = checks['voice_similarity'].get('score')
        causes.append(f'声纹相似度偏低（{sc} < {checks["voice_similarity"]["threshold"]}），音色发生漂移或混入环境噪底')
        if revised_h3 and 'strictly preserve vocal timbre of <Audio 1>' not in revised_h3:
            revised_h3 += '\n[Critic Fix] Strictly match vocal timbre, pitch, and cadence of <Audio 1> with clean room acoustics.'

    if 'motion_dynamics' in failed:
        sc = checks['motion_dynamics'].get('score')
        max_thr = checks['motion_dynamics'].get('maxThreshold')
        if max_thr is not None and sc is not None and float(sc) > float(max_thr):
            causes.append(f'画面动态指数超过上限（{sc} > {max_thr}），疑似画面崩坏或镜头剧烈抖动')
            if revised_h3 and 'steady controlled tripod camera' not in revised_h3:
                revised_h3 += '\n[Critic Fix] Use steady controlled cinema tripod camera and coherent physical motion without visual distortion.'
        else:
            causes.append(f'画面动态指数过低（{sc} < {checks["motion_dynamics"]["threshold"]}），人物接近静态站桩')
            if '缓推' not in revised_prompt and '推轨' not in revised_prompt:
                revised_prompt = revised_prompt.rstrip('。') + '，镜头缓慢前推并伴随明显肢体与眼神动作变化。'
            if revised_h3 and 'dynamic push-in camera movement' not in revised_h3:
                revised_h3 += '\n[Critic Fix] Add decisive physical gesture and smooth dynamic push-in camera movement; avoid static standing pose.'

    if 'text_overlay' in failed:
        hits = checks['text_overlay'].get('hits') or []
        causes.append(f'检测到画面存在 {len(hits)} 处疑似生成硬字幕污染，需拦截防双层字幕')
        if os.environ.get('SUBTITLE_REPAIR', '0') == '1':
            action = 'subtitle_repair'
        else:
            action = 'reseed_retry'

    return {
        'engine': 'rule_critic',
        'rootCause': '；'.join(causes) if causes else '综合指标未达标，建议微调构图与动作节拍后局部重拍。',
        'action': action,
        'revisedPrompt': revised_prompt,
        'revisedH3Prompt': revised_h3,
        'suggestedDuration': suggested_dur,
    }


def diagnose_and_rewrite(report, shot, agent=None):
    """Ask DeepSeek (StoryboardAgent credentials) to attribute QA failures and rewrite Prompt/Duration."""
    if report.get('passed'):
        return {
            'engine': 'none',
            'rootCause': '全部感知指标通过质检，无需返工。',
            'action': 'pass',
            'revisedPrompt': shot.get('prompt', ''),
            'revisedH3Prompt': shot.get('h3Prompt', ''),
            'suggestedDuration': int(shot.get('duration') or media.SHOT_SECONDS),
        }

    fallback = _rule_attribution(report, shot)
    if agent is None or not getattr(agent, 'url', None):
        return fallback

    sys_prompt = (
        '你是 AI 影视生产质检归因专家（Tool-Augmented Multimodal Critic）。'
        '你将收到由 InsightFace/CLIP/FunASR/CAM++/OpenCV 产出的量化体检 JSON 与当前镜头 Prompt。'
        '请精准归因失败原因，并针对性改写中文 prompt、英文 h3Prompt（如有）或建议延长单镜时长（4-8秒）。'
        '【绝对铁律】若当前镜头有 dialogue 台词，revisedH3Prompt 中必须逐字包含 <d>[Chinese] 原台词</d> 并指示 <Subject 1> (S1) 在 00:00.200 立即完整说出（严禁只写 speaking the full line 却删掉中文台词！）。'
        '严格输出合法 JSON：{"rootCause":"中文归因诊断(<=120字)","action":"rewrite_prompt|increase_duration|human_review",'
        '"revisedPrompt":"改写后的中文镜头提示词","revisedH3Prompt":"改写后的英文h3Prompt(若原无则空字符串)","suggestedDuration":5}'
    )
    user_payload = {
        'failedChecks': report.get('failedChecks'),
        'checks': report.get('checks'),
        'shot': {
            'index': shot.get('index'),
            'duration': shot.get('duration', media.SHOT_SECONDS),
            'characterId': shot.get('characterId', ''),
            'sceneId': shot.get('sceneId', ''),
            'dialogue': shot.get('dialogue', ''),
            'prompt': shot.get('prompt', ''),
            'h3Prompt': shot.get('h3Prompt', ''),
        },
    }
    headers = {'Authorization': f'Bearer {agent.api_key}'} if getattr(agent, 'api_key', None) else None
    payload = {
        'model': agent.model,
        'temperature': 0.35,
        'max_tokens': 1600,
        'response_format': {'type': 'json_object'},
        'messages': [
            {'role': 'system', 'content': sys_prompt},
            {'role': 'user', 'content': json.dumps(user_payload, ensure_ascii=False)},
        ],
    }
    try:
        reply = media.request_json(agent.url, payload=payload, headers=headers, timeout=45)
        content = reply['choices'][0]['message']['content']
        content = re.sub(r'<think>.*?</think>', '', content, flags=re.DOTALL).strip()
        start, end = content.find('{'), content.rfind('}')
        if start != -1 and end > start:
            parsed = json.loads(content[start:end + 1])
            dur = int(parsed.get('suggestedDuration') or fallback['suggestedDuration'])
            dur = max(media.MIN_SHOT_SECONDS, min(media.MAX_SHOT_SECONDS, dur))
            rev_h3 = str(parsed.get('revisedH3Prompt') if parsed.get('revisedH3Prompt') is not None else fallback['revisedH3Prompt'])[:4000]
            spoken = (shot.get('dialogue') or '').strip()
            if rev_h3 and spoken:
                core = re.sub(r'\s+', '', spoken)[:6]
                if core and core not in rev_h3:
                    rev_h3 = (
                        f'{rev_h3}\n[Critic Audio Guard] <Subject 1> (S1) speaks immediately at 00:00.200 '
                        f'in full clear Chinese using <Audio 1>: <d>[Chinese] {spoken}</d>'
                    )[:4000]
            return {
                'engine': f'deepseek:{agent.model}',
                'rootCause': str(parsed.get('rootCause') or fallback['rootCause'])[:260],
                'action': parsed.get('action') if parsed.get('action') in ('rewrite_prompt', 'increase_duration', 'human_review') else fallback['action'],
                'revisedPrompt': str(parsed.get('revisedPrompt') or fallback['revisedPrompt'])[:2000],
                'revisedH3Prompt': rev_h3,
                'suggestedDuration': dur,
            }
    except Exception:
        pass
    return fallback
