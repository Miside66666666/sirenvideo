#!/usr/bin/env bash
set -euo pipefail

# Story-Rework v7 Cloud Host Provisioning (isolated venv, CPU-only QA stack)
STORY_ROOT="${STORY_ROOT:-/root/story-rework}"
VENV_DIR="${VENV_DIR:-/root/story-venv}"
REQ_FILE="${STORY_ROOT}/deploy/requirements-cloud.txt"

echo "=== [1/5] Checking base environment ==="
python3 --version
nproc
nvidia-smi --query-gpu=name,memory.total --format=csv,noheader || true

echo "=== [2/5] Creating isolated Python venv at ${VENV_DIR} ==="
PY_BASE="/root/miniconda3/bin/python"
if [ ! -x "${PY_BASE}" ]; then PY_BASE="python3"; fi
if [ ! -x "${VENV_DIR}/bin/pip" ]; then
    rm -rf "${VENV_DIR}"
    "${PY_BASE}" -m venv "${VENV_DIR}"
fi
# shellcheck disable=SC1091
source "${VENV_DIR}/bin/activate"
pip install --upgrade pip wheel -i https://pypi.tuna.tsinghua.edu.cn/simple

echo "=== [3/5] Installing CPU-only PyTorch + QA/Mastering dependencies ==="
pip install torch torchvision torchaudio --index-url https://download.pytorch.org/whl/cpu
pip install -r "${REQ_FILE}"

echo "=== [4/5] Verifying CJK fonts & FFmpeg NVENC ==="
if ! fc-list :lang=zh | grep -q .; then
    echo "Installing fonts-noto-cjk..."
    apt-get update -qq && apt-get install -y -qq fonts-noto-cjk fontconfig
    fc-cache -f
fi
fc-list :lang=zh | head -n 5

if ffmpeg -hide_banner -encoders 2>/dev/null | grep -q h264_nvenc; then
    echo "FFmpeg h264_nvenc available: $(which ffmpeg)"
else
    echo "WARNING: h264_nvenc not found in system ffmpeg; backend will auto-fallback to libx264 (or set FFMPEG_BIN)."
fi

echo "=== [5/5] Pre-warming CPU QA models (SenseVoiceSmall / RapidOCR / InsightFace / CLIP) ==="
python - <<'PY'
import os
os.environ['QA_DEVICE'] = 'cpu'
try:
    from rapidocr_onnxruntime import RapidOCR
    RapidOCR()
    print('RapidOCR ready.')
except Exception as e:
    print(f'RapidOCR warmup skipped: {e}')

try:
    from funasr import AutoModel
    AutoModel(model='iic/SenseVoiceSmall', device='cpu', disable_update=True)
    print('SenseVoiceSmall ready.')
except Exception as e:
    print(f'SenseVoiceSmall warmup skipped: {e}')

try:
    from insightface.app import FaceAnalysis
    app = FaceAnalysis(name='buffalo_l', providers=['CPUExecutionProvider'])
    app.prepare(ctx_id=-1, det_size=(320, 320))
    print('InsightFace buffalo_l ready.')
except Exception as e:
    print(f'InsightFace warmup skipped: {e}')

try:
    import open_clip
    open_clip.create_model_and_transforms('ViT-B-32', pretrained='laion2b_s34b_b79k')
    print('open_clip ViT-B-32 ready.')
except Exception as e:
    print(f'open_clip warmup skipped: {e}')
PY

echo "=== Cloud setup complete! Next: configure ${STORY_ROOT}/.env and run deploy/start_all.sh ==="
