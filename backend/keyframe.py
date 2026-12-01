"""Stage 6: Keyframe-First Composition + Z-Image-Turbo img2img Fusion + CPU Quality Gate.

Locks scene, framing, and character placement into a concrete 1344x768 opening frame BEFORE video generation,
using only the existing cloud Z-Image-Turbo + MiniMax H3 models.
Controlled by KEYFRAME_FIRST=0|1 (default 0 until A/B benchmark passes).
"""
from __future__ import annotations
import os
import re
import tempfile
from pathlib import Path

try:
    import cv2
except ImportError:  # pragma: no cover
    cv2 = None
try:
    import numpy as np
except ImportError:  # pragma: no cover
    np = None
try:
    from PIL import Image, ImageOps
except ImportError:  # pragma: no cover
    Image = None
    ImageOps = None

import critic_qa
import media


def is_enabled():
    return os.environ.get('KEYFRAME_FIRST', '0') == '1'


def default_denoise():
    try:
        return max(0.15, min(0.65, float(os.environ.get('KEYFRAME_DENOISE', '0.35'))))
    except ValueError:
        return 0.35


def normalize_placement(placement=None):
    p = placement if isinstance(placement, dict) else {}
    try:
        x = max(0.15, min(0.85, float(p.get('x', 0.5))))
    except (TypeError, ValueError):
        x = 0.5
    scale = str(p.get('scale') or 'medium').strip().lower()
    if scale not in ('close', 'medium', 'wide'):
        scale = 'medium'
    facing = str(p.get('facing') or 'right').strip().lower()
    if facing not in ('left', 'right'):
        facing = 'right'
    return {'x': round(x, 2), 'scale': scale, 'facing': facing}


def keyframe_cache_path(novel_dir: Path, scene_id: str, char_id: str, placement=None) -> Path:
    pl = normalize_placement(placement)
    sid = re.sub(r'[^a-zA-Z0-9_-]+', '_', str(scene_id or '').strip().lower()).strip('_')[:48] or 'scene'
    cid = re.sub(r'[^a-zA-Z0-9_-]+', '_', str(char_id or '').strip().lower()).strip('_')[:32] or 'char'
    cache_dir = Path(novel_dir) / 'keyframes'
    cache_dir.mkdir(parents=True, exist_ok=True)
    return cache_dir / f'{sid}__{cid}__{pl["scale"]}_{pl["facing"]}.png'


def cutout_portrait(portrait_path: Path) -> Image.Image:
    """Segment a studio character portrait (plain neutral gray background) into clean RGBA with soft edge feathering."""
    bgr = critic_qa._imread_unicode(portrait_path)
    if bgr is None:
        raise ValueError(f'无法读取角色立绘：{portrait_path}')
    h, w = bgr.shape[:2]
    rgb = cv2.cvtColor(bgr, cv2.COLOR_BGR2RGB)
    lab = cv2.cvtColor(bgr, cv2.COLOR_BGR2LAB).astype(np.float32)

    # Estimate studio background color from top/left/right border strips
    border_pixels = np.concatenate([
        lab[:max(4, h // 20), :, :].reshape(-1, 3),
        lab[:, :max(4, w // 20), :].reshape(-1, 3),
        lab[:, -max(4, w // 20):, :].reshape(-1, 3),
    ], axis=0)
    bg_med = np.median(border_pixels, axis=0)
    dist = np.linalg.norm(lab - bg_med[None, None, :], axis=2)

    # Background candidates: close to border neutral studio color
    bg_cand = (dist < 22.0).astype(np.uint8)
    # Keep only background components connected to the image edges (protects interior light clothing!)
    num_labels, labels = cv2.connectedComponents(bg_cand, connectivity=4)
    edge_labels = set()
    edge_labels.update(np.unique(labels[0, :]).tolist())
    edge_labels.update(np.unique(labels[:, 0]).tolist())
    edge_labels.update(np.unique(labels[:, -1]).tolist())
    edge_labels.discard(0)

    is_bg = np.isin(labels, list(edge_labels)).astype(np.uint8)
    fg_mask = (1 - is_bg) * 255

    # Clean speckles & soften edges
    kernel = cv2.getStructuringElement(cv2.MORPH_ELLIPSE, (5, 5))
    fg_mask = cv2.morphologyEx(fg_mask, cv2.MORPH_CLOSE, kernel, iterations=2)
    fg_mask = cv2.morphologyEx(fg_mask, cv2.MORPH_OPEN, kernel, iterations=1)
    alpha = cv2.GaussianBlur(fg_mask, (5, 5), 1.4)

    rgba = np.dstack([rgb, alpha]).astype(np.uint8)
    return Image.fromarray(rgba, mode='RGBA')


def compose(scene_path: Path, cutout_rgba: Image.Image, placement=None, target_size=(1344, 768)) -> Image.Image:
    """Composite RGBA character cutout onto pre-cropped target_size scene plate with subtle ambient tint match."""
    pl = normalize_placement(placement)
    tw, th = int(target_size[0]), int(target_size[1])

    scene = Image.open(scene_path).convert('RGB')
    # Cover-fit without aspect-ratio stretching (H3 I2V stretches mismatched inputs!)
    scene = ImageOps.fit(scene, (tw, th), method=Image.Resampling.LANCZOS, centering=(0.5, 0.5))

    fg = cutout_rgba.convert('RGBA')
    if pl['facing'] == 'left':
        fg = ImageOps.mirror(fg)

    # Trim empty transparent margins so placement math is consistent
    bbox = fg.getbbox()
    if bbox:
        fg = fg.crop(bbox)

    scale_height_ratio = {'close': 0.92, 'medium': 0.78, 'wide': 0.58}[pl['scale']]
    fg_h = max(64, int(round(th * scale_height_ratio)))
    fg_w = max(64, int(round(fg.width * (fg_h / max(1, fg.height)))))
    fg = fg.resize((fg_w, fg_h), Image.Resampling.LANCZOS)

    # Gentle ambient color harmonization (blend 12% of scene average chroma onto foreground)
    scene_arr = np.asarray(scene, dtype=np.float32)
    scene_mean = scene_arr.mean(axis=(0, 1))
    fg_arr = np.asarray(fg, dtype=np.float32)
    rgb_fg = fg_arr[:, :, :3]
    fg_mean = np.maximum(1.0, rgb_fg.mean(axis=(0, 1)))
    gain = np.clip(scene_mean / fg_mean, 0.85, 1.18)
    rgb_tinted = np.clip(rgb_fg * (0.88 + 0.12 * gain[None, None, :]), 0, 255)
    fg_arr[:, :, :3] = rgb_tinted
    fg_tinted = Image.fromarray(fg_arr.astype(np.uint8), mode='RGBA')

    cx = int(round(tw * pl['x']))
    paste_x = max(-fg_w // 4, min(tw - (fg_w * 3) // 4, cx - fg_w // 2))
    paste_y = th - fg_h

    canvas = scene.convert('RGBA')
    canvas.alpha_composite(fg_tinted, dest=(paste_x, paste_y))
    return canvas.convert('RGB')


def check_keyframe_gate(kf_path: Path, portrait_path: Path, scene_path: Path, *, face_min=0.40, scene_min=0.45):
    """CPU quality gate on a synthesized opening keyframe before spending H3 video compute."""
    kf_bgr = critic_qa._imread_unicode(kf_path)
    if kf_bgr is None:
        return {'passed': False, 'reason': '无法读取合成关键帧'}

    face_rep = critic_qa.check_face_similarity(kf_path, portrait_path, threshold=face_min, frames=[kf_bgr])
    scene_rep = critic_qa.check_scene_similarity(kf_path, scene_path, threshold=scene_min, frames=[kf_bgr])
    # Single-frame OCR / stroke check on keyframe
    ocr_engine = critic_qa._get_rapidocr()
    ocr_clean = True
    if ocr_engine is not None:
        try:
            res, _ = ocr_engine(kf_bgr)
            for entry in (res or []):
                if len(entry) >= 3 and float(entry[2] or 0) >= 0.65 and len(critic_qa._CJK_CHAR_RE.findall(str(entry[1]))) >= 2:
                    ocr_clean = False
                    break
        except Exception:
            pass
    else:
        ocr_clean = len(critic_qa._opencv_subtitle_boxes_fallback(kf_bgr)) == 0

    passed = bool(face_rep.get('passed')) and bool(scene_rep.get('passed')) and ocr_clean
    reasons = []
    if not face_rep.get('passed'):
        reasons.append(f'人脸相似度偏低({face_rep.get("score")})')
    if not scene_rep.get('passed'):
        reasons.append(f'场景相似度偏低({scene_rep.get("score")})')
    if not ocr_clean:
        reasons.append('关键帧检出疑似文字')
    return {
        'passed': passed,
        'faceScore': face_rep.get('score'),
        'sceneScore': scene_rep.get('score'),
        'ocrClean': ocr_clean,
        'reason': '；'.join(reasons) if reasons else '关键帧通过闸门',
    }


def build_keyframe(
    base_url: str,
    scene_path: Path,
    portrait_path: Path,
    prompt: str,
    out_path: Path,
    placement=None,
    *,
    denoise=None,
    max_retries: int = 2,
):
    """Compose + Z-Image-Turbo img2img fuse + CPU gate. Returns out_path if passed, else None (caller falls back)."""
    if not (scene_path and Path(scene_path).is_file() and portrait_path and Path(portrait_path).is_file()):
        return None
    base_denoise = default_denoise() if denoise is None else float(denoise)
    out_path = Path(out_path)
    out_path.parent.mkdir(parents=True, exist_ok=True)
    if out_path.is_file() and out_path.stat().st_size > 4000:
        return out_path

    cutout = cutout_portrait(Path(portrait_path))
    raw_img = compose(Path(scene_path), cutout, placement=placement, target_size=(1344, 768))

    with tempfile.TemporaryDirectory(prefix='kf_build_') as tmp:
        raw_png = Path(tmp) / 'raw_composite.png'
        raw_img.save(raw_png, format='PNG')
        for attempt in range(max_retries + 1):
            cur_denoise = max(0.20, round(base_denoise - attempt * 0.05, 2))
            cand_png = Path(tmp) / f'fused_{attempt}.png'
            try:
                media.generate_img2img_ref(
                    base_url, raw_png, prompt, cand_png,
                    denoise=cur_denoise,
                    prefix=f'i2i/kf_{out_path.stem}',
                )
            except Exception as exc:
                print(f'[keyframe] Z-Image img2img attempt {attempt + 1} failed: {exc}', flush=True)
                continue
            gate = check_keyframe_gate(cand_png, Path(portrait_path), Path(scene_path))
            if gate['passed']:
                tmp_final = out_path.with_suffix('.part.png')
                tmp_final.write_bytes(cand_png.read_bytes())
                tmp_final.replace(out_path)
                return out_path
            print(f'[keyframe] gate rejected attempt {attempt + 1}: {gate["reason"]}', flush=True)
    return None
