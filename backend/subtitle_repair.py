"""Stage 5 (Optional): Local subtitle inpainting wrapper (YaoFANGUK/video-subtitle-remover STTN mode).

Enabled only when SUBTITLE_REPAIR=1 and VSR_SCRIPT points to video-subtitle-remover's backend/main.py.
Re-checks the repaired video with critic_qa.check_text_overlay(); returns None on failure so caller falls back to reseed retry.
"""
import os
import subprocess
import sys
from pathlib import Path

import critic_qa


def is_enabled():
    return os.environ.get('SUBTITLE_REPAIR', '0') == '1'


def union_boxes(hits, width, height, pad=8):
    if not hits:
        return None
    xs1, ys1, xs2, ys2 = [], [], [], []
    for h in hits:
        box = h.get('box')
        if not box or len(box) != 4:
            continue
        xs1.append(int(box[0]))
        ys1.append(int(box[1]))
        xs2.append(int(box[2]))
        ys2.append(int(box[3]))
    if not xs1:
        return None
    xmin = max(0, min(xs1) - pad)
    ymin = max(0, min(ys1) - pad)
    xmax = min(int(width), max(xs2) + pad)
    ymax = min(int(height), max(ys2) + pad)
    return (ymin, ymax, xmin, xmax)


def repair_burned_subtitles(source_mp4: Path, target_mp4: Path, hits, width: int, height: int):
    """Run STTN inpainting over the OCR-detected subtitle region and re-verify via OCR."""
    vsr_script = (os.environ.get('VSR_SCRIPT') or '').strip()
    if not vsr_script or not Path(vsr_script).is_file():
        return None
    coords = union_boxes(hits, width, height, pad=8)
    if coords is None:
        return None
    ymin, ymax, xmin, xmax = coords
    tmp_out = target_mp4.with_name(f'.{target_mp4.stem}.vsr.part.mp4')
    try:
        cmd = [
            sys.executable, vsr_script,
            '-i', str(source_mp4),
            '-o', str(tmp_out),
            '--inpaint-mode', os.environ.get('VSR_MODE', 'sttn-auto'),
            '--subtitle-area-coords', str(ymin), str(ymax), str(xmin), str(xmax),
        ]
        subprocess.run(cmd, check=True, capture_output=True, text=True, timeout=180)
        if not tmp_out.is_file() or tmp_out.stat().st_size < 1000:
            return None
        recheck = critic_qa.check_text_overlay(tmp_out)
        if not recheck.get('passed'):
            tmp_out.unlink(missing_ok=True)
            return None
        tmp_out.replace(target_mp4)
        return target_mp4
    except Exception:
        tmp_out.unlink(missing_ok=True)
        return None
