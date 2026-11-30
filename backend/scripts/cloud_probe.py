"""Stage 0: Read-only cloud environment probe for Story-Rework v7 migration."""
import argparse
import json
import os
import sys
from datetime import datetime, timezone
from pathlib import Path

BACKEND_DIR = Path(__file__).resolve().parent.parent
PROJECT_DIR = BACKEND_DIR.parent
if str(BACKEND_DIR) not in sys.path:
    sys.path.insert(0, str(BACKEND_DIR))

import cloud_multi_gpu


def load_dotenv(path: Path):
    if not path.is_file():
        return
    for raw in path.read_text(encoding='utf-8', errors='replace').splitlines():
        line = raw.strip()
        if not line or line.startswith('#') or '=' not in line:
            continue
        k, v = line.split('=', 1)
        k = k.strip()
        v = v.strip().strip('"').strip("'")
        if k and k not in os.environ:
            os.environ[k] = v


REMOTE_PROBE_PY = r"""
python3 - <<'PY'
import json, os, shutil, subprocess, urllib.request

def run(cmd):
    try:
        return subprocess.check_output(cmd, shell=True, text=True, stderr=subprocess.STDOUT, timeout=15).strip()
    except Exception as exc:
        return f'ERR: {exc}'

def run_clean(cmd):
    try:
        return subprocess.check_output(cmd, shell=True, text=True, stderr=subprocess.DEVNULL, timeout=15).strip()
    except Exception:
        return ''

nproc_raw = run_clean('nproc')
nproc = int(nproc_raw) if nproc_raw.isdigit() else 0

free_g = run_clean('free -g')
df_h = run_clean('df -h')

persistent_candidates = []
for cand in ('/root/autodl-tmp', '/root/shared-nvme', '/root/data', '/workspace', '/data', '/mnt'):
    if os.path.isdir(cand):
        stat = run_clean(f'df -h {cand} | tail -n 1')
        persistent_candidates.append({'path': cand, 'df': stat})

nvidia_csv = run_clean('nvidia-smi --query-gpu=index,name,memory.total,driver_version --format=csv')
ffmpeg_ver = run_clean('ffmpeg -version | head -n 2')
ffmpeg_encoders_raw = run_clean('ffmpeg -hide_banner -encoders 2>/dev/null | grep -E "nvenc|libx264"')
has_h264_nvenc = 'h264_nvenc' in ffmpeg_encoders_raw
has_libx264 = 'libx264' in ffmpeg_encoders_raw

python_ver = run_clean('python3 --version')

# Detect ComfyUI path and python (same heuristic as cloud_multi_gpu.py)
comfy_dir = ''
comfy_python = ''
procs = run_clean("ps -eo pid,args | grep -E 'main\\.py' | grep -v grep | grep -v SCREEN")
for line in procs.splitlines():
    parts = line.strip().split(None, 1)
    if len(parts) < 2:
        continue
    pid, cmd = parts
    exe = run_clean(f'readlink -f /proc/{pid}/exe')
    if exe and 'python' in exe:
        comfy_python = exe
    for tok in cmd.split():
        if tok.endswith('main.py') and '/' in tok:
            comfy_dir = tok.rsplit('/', 1)[0]
    if comfy_python and not comfy_dir:
        cwd = run_clean(f'readlink -f /proc/{pid}/cwd')
        if cwd and os.path.isfile(os.path.join(cwd, 'main.py')):
            comfy_dir = cwd

if not comfy_dir:
    for cand in ('/root/ComfyUI', '/workspace/ComfyUI', '/opt/ComfyUI', '/home/ComfyUI'):
        if os.path.isfile(os.path.join(cand, 'main.py')):
            comfy_dir = cand
            break

if not comfy_python or '/' not in comfy_python:
    for cand in ('/root/miniconda3/envs/comfyui/bin/python', '/root/miniconda3/bin/python', '/opt/conda/bin/python', shutil.which('python3') or 'python3'):
        if cand and os.access(cand, os.X_OK):
            comfy_python = cand
            break

# Query ComfyUI object_info on 8188
comfy_reachable = False
comfy_node_count = 0
comfy_flags = {
    'MiniMaxH3ImageToVideo': False,
    'MiniMaxH3ReferenceToVideo': False,
    'ImageCompositeMasked': False,
    'VAEEncode': False,
    'h3GuideNodes': [],
    'mattingNodes': [],
}
comfy_error = ''
try:
    with urllib.request.urlopen('http://127.0.0.1:8188/object_info', timeout=8) as resp:
        obj = json.loads(resp.read().decode('utf-8', errors='replace'))
    comfy_reachable = True
    names = sorted(obj.keys())
    comfy_node_count = len(names)
    for exact in ('MiniMaxH3ImageToVideo', 'MiniMaxH3ReferenceToVideo', 'ImageCompositeMasked', 'VAEEncode'):
        comfy_flags[exact] = exact in obj
    comfy_flags['h3GuideNodes'] = [
        n for n in names
        if 'guide' in n.lower() and ('h3' in n.lower() or 'minimax' in n.lower())
    ]
    comfy_flags['mattingNodes'] = [
        n for n in names
        if any(tok in n.lower() for tok in ('rmbg', 'birefnet', 'rembg', 'inspyrenet', 'segmentanything', 'sam2'))
    ]
    comfy_flags['h3AllNodes'] = [n for n in names if 'minimax' in n.lower() or 'h3' in n.lower()]
    comfy_schemas = {}
    for target_node in ('MiniMaxH3AddGuide', 'MiniMaxH3ReferenceToVideo', 'MiniMaxH3ImageToVideo', 'LayerMask: RmBgUltra V2', 'easy imageRemBg'):
        if target_node in obj:
            spec = obj[target_node]
            comfy_schemas[target_node] = {
                'required': list((spec.get('input', {}).get('required') or {}).keys()),
                'optional': list((spec.get('input', {}).get('optional') or {}).keys()),
                'output': spec.get('output'),
                'output_name': spec.get('output_name'),
            }
except Exception as exc:
    comfy_error = str(exc)
    comfy_schemas = {}

zh_fonts = [l for l in run_clean('fc-list :lang=zh | head -n 15').splitlines() if l.strip()]

bing_head = run_clean('curl -sI --max-time 6 https://speech.platform.bing.com | head -n 5')
edge_tts_reachable = ('HTTP/' in bing_head)

print(json.dumps({
    'nproc': nproc,
    'freeG': free_g,
    'dfH': df_h,
    'persistentCandidates': persistent_candidates,
    'nvidiaSmi': nvidia_csv,
    'pythonVersion': python_ver,
    'ffmpegVersion': ffmpeg_ver,
    'ffmpegEncoders': ffmpeg_encoders_raw.splitlines(),
    'hasH264Nvenc': has_h264_nvenc,
    'hasLibx264': has_libx264,
    'comfyDir': comfy_dir,
    'comfyPython': comfy_python,
    'comfyReachable8188': comfy_reachable,
    'comfyNodeCount': comfy_node_count,
    'comfyFlags': comfy_flags,
    'comfyNodeSchemas': comfy_schemas,
    'comfyError': comfy_error,
    'zhFonts': zh_fonts,
    'edgeTtsReachable': edge_tts_reachable,
    'edgeTtsHeader': bing_head,
}, ensure_ascii=False))
PY
"""


def main():
    load_dotenv(PROJECT_DIR / '.env')
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--host', default=os.environ.get('CLOUD_SSH_HOST', ''))
    parser.add_argument('--port', type=int, default=int(os.environ.get('CLOUD_SSH_PORT', '22')))
    parser.add_argument('--user', default=os.environ.get('CLOUD_SSH_USER', 'root'))
    parser.add_argument('--password-env', default='CLOUD_SSH_PASSWORD')
    parser.add_argument('--out', type=Path, default=PROJECT_DIR / 'docs' / 'cloud_probe_report.json')
    args = parser.parse_args()

    password = os.environ.get(args.password_env, '')
    if not args.host or not password:
        raise SystemExit('缺少 CLOUD_SSH_HOST 或 CLOUD_SSH_PASSWORD，无法连接云端。')

    client = cloud_multi_gpu.ssh_connect(args.host, args.port, args.user, password)
    try:
        raw = cloud_multi_gpu.ssh_exec(client, REMOTE_PROBE_PY)
    finally:
        client.close()

    lines = [ln for ln in raw.splitlines() if ln.strip()]
    data = json.loads(lines[-1])
    report = {
        'probedAt': datetime.now(timezone.utc).isoformat(),
        'host': args.host,
        'port': args.port,
        **data,
    }
    args.out.parent.mkdir(parents=True, exist_ok=True)
    tmp = args.out.with_suffix('.part.json')
    tmp.write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding='utf-8')
    tmp.replace(args.out)

    print(f'Cloud probe report saved to {args.out}')
    print(f"CPU cores: {report['nproc']} | Python: {report['pythonVersion']}")
    print(f"GPU:\n{report['nvidiaSmi']}")
    print(f"FFmpeg NVENC: {report['hasH264Nvenc']} | libx264: {report['hasLibx264']}")
    print(f"ComfyUI: dir={report['comfyDir']} | py={report['comfyPython']} | :8188 reachable={report['comfyReachable8188']} ({report['comfyNodeCount']} nodes)")
    print(f"ComfyUI flags: {json.dumps(report['comfyFlags'], ensure_ascii=False)}")
    print(f"Persistent dirs: {report['persistentCandidates']}")
    print(f"ZH fonts found: {len(report['zhFonts'])} | Edge-TTS reachable: {report['edgeTtsReachable']}")


if __name__ == '__main__':
    main()
