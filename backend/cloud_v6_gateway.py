"""Cloud RTX 4090 v6.0 Audio & LipSync Microservice Gateway (runs on cloud port 18200).

Design principles:
- Zero dependency pollution with ComfyUI (/root/miniconda3/envs/comfyui stays untouched!).
- Supports both single-item and high-throughput BATCH endpoints (/tts/synthesize_batch, /lipsync/run_batch)
  so 7.5GB IndexTTS-2 and 5GB LatentSync-1.6 load ONCE per chapter/passage on GPU, process all shots at
  blazing RTX 4090 speed, and immediately exit the worker subprocess to return 100% of VRAM to ComfyUI!
"""
import base64
import json
import os
import shutil
import subprocess
import tempfile
from pathlib import Path
from fastapi import FastAPI, HTTPException
from pydantic import BaseModel, Field

app = FastAPI(title='MirrorSeq Cloud v6.0 Acting Voice & LipSync Gateway')

STUDIO_ROOT = Path('/root/v6_studio')
INDEXTTS_DIR = STUDIO_ROOT / 'index-tts'
INDEXTTS_PY = Path('/root/miniconda3/envs/indextts/bin/python')
LATENTSYNC_DIR = STUDIO_ROOT / 'LatentSync'
MUSETALK_DIR = STUDIO_ROOT / 'MuseTalk'
LATENTSYNC_PY = Path('/root/miniconda3/envs/latentsync/bin/python')


class TTSItem(BaseModel):
    id: str = 'shot'
    text: str
    ref_audio_b64: str
    ref_filename: str = 'ref.wav'
    emo_vector: list[float] = Field(default_factory=lambda: [0.0, 0.0, 0.0, 0.0, 0.0, 0.0, 0.0, 0.35])
    emo_alpha: float = 0.72
    emo_text: str = ''
    speed: float = 1.0


class TTSBatchRequest(BaseModel):
    items: list[TTSItem]


class LipSyncRequest(BaseModel):
    engine: str = 'latentsync15'
    video_b64: str
    audio_b64: str
    inference_steps: int = 16
    guidance_scale: float = 1.5


class LipSyncBatchItem(BaseModel):
    id: str
    video_b64: str
    audio_b64: str


class LipSyncBatchRequest(BaseModel):
    engine: str = 'latentsync15'
    items: list[LipSyncBatchItem]
    inference_steps: int = 16
    guidance_scale: float = 1.5


def _detect_indextts_ready():
    cfg = INDEXTTS_DIR / 'checkpoints' / 'config.yaml'
    return cfg.is_file() and INDEXTTS_PY.is_file()


def _detect_latentsync_ready():
    ckpt = LATENTSYNC_DIR / 'checkpoints' / 'latentsync_unet.pt'
    return ckpt.is_file() and LATENTSYNC_PY.is_file()


def _detect_musetalk_ready():
    ckpt = MUSETALK_DIR / 'models' / 'musetalkV15' / 'unet.pth'
    return ckpt.is_file() and LATENTSYNC_PY.is_file()


@app.get('/health')
def health():
    disk = shutil.disk_usage('/')
    return {
        'ok': True,
        'indextts2': _detect_indextts_ready(),
        'latentsync15': _detect_latentsync_ready(),
        'musetalk15': _detect_musetalk_ready(),
        'diskFreeGB': round(disk.free / (1024 ** 3), 2),
    }


def _run_indextts_batch(items: list[TTSItem]):
    if not _detect_indextts_ready():
        raise HTTPException(status_code=503, detail='IndexTTS-2 is missing checkpoints or env.')
    work = Path(tempfile.mkdtemp(prefix='v6_tts_batch_'))
    try:
        jobs = []
        any_emo_text = False
        for idx, it in enumerate(items):
            ref_wav = work / f'ref_{idx:03d}_{Path(it.ref_filename).name or "ref.wav"}'
            ref_wav.write_bytes(base64.b64decode(it.ref_audio_b64))
            out_wav = work / f'out_{idx:03d}.wav'
            if it.emo_text:
                any_emo_text = True
            jobs.append({
                'id': it.id,
                'text': it.text,
                'spk_audio_prompt': str(ref_wav),
                'output_path': str(out_wav),
                'emo_vector': it.emo_vector,
                'emo_alpha': it.emo_alpha,
                'emo_text': it.emo_text,
            })
        manifest = work / 'manifest.json'
        manifest.write_text(json.dumps({'use_qwen_emo': any_emo_text, 'jobs': jobs}, ensure_ascii=False), encoding='utf-8')

        worker_code = r"""
import json, os, sys, time
os.environ['HF_ENDPOINT'] = 'https://hf-mirror.com'
import indextts.utils.model_download as md
md._USING_MODELSCOPE = True
from indextts.infer_v2 import IndexTTS2

data = json.loads(open(sys.argv[1], encoding='utf-8').read())
t0 = time.time()
tts = IndexTTS2(
    cfg_path='checkpoints/config.yaml',
    model_dir='checkpoints',
    use_fp16=True,
    use_cuda_kernel=False,
    use_qwen_emo=bool(data.get('use_qwen_emo')),
)
print(f'LOADED IndexTTS-2 on {tts.device} in {time.time()-t0:.1f}s', flush=True)

for idx, job in enumerate(data['jobs']):
    ts = time.time()
    kw = dict(
        spk_audio_prompt=job['spk_audio_prompt'],
        text=job['text'],
        output_path=job['output_path'],
        emo_vector=job['emo_vector'],
        emo_alpha=job['emo_alpha'],
    )
    if job.get('emo_text') and data.get('use_qwen_emo'):
        kw['use_emo_text'] = True
        kw['emo_text'] = job['emo_text']
    tts.infer(**kw)
    print(f'  [{idx+1}/{len(data["jobs"])}] {job["id"]} done in {time.time()-ts:.2f}s', flush=True)
"""
        worker_py = work / 'run_batch_tts.py'
        worker_py.write_text(worker_code, encoding='utf-8')
        env = os.environ.copy()
        env['HF_ENDPOINT'] = 'https://hf-mirror.com'
        env['PYTHONPATH'] = str(INDEXTTS_DIR)
        timeout_sec = max(300, 180 + len(items) * 25)
        p = subprocess.run([str(INDEXTTS_PY), '-u', str(worker_py), str(manifest)], cwd=str(INDEXTTS_DIR), env=env,
                           capture_output=True, text=True, timeout=timeout_sec)
        if p.returncode != 0:
            raise HTTPException(status_code=500, detail=f'IndexTTS2 batch failed: {(p.stderr or p.stdout)[-1200:]}')

        results = []
        for job in jobs:
            out_p = Path(job['output_path'])
            if not out_p.is_file():
                raise HTTPException(status_code=500, detail=f'Missing TTS output for {job["id"]}')
            results.append({
                'id': job['id'],
                'audio_b64': base64.b64encode(out_p.read_bytes()).decode('ascii'),
            })
        return results, p.stdout[-600:]
    finally:
        shutil.rmtree(work, ignore_errors=True)


@app.post('/tts/synthesize')
def tts_synthesize(req: TTSItem):
    results, log = _run_indextts_batch([req])
    return {'ok': True, 'audio_b64': results[0]['audio_b64'], 'log': log}


@app.post('/tts/synthesize_batch')
def tts_synthesize_batch(req: TTSBatchRequest):
    results, log = _run_indextts_batch(req.items)
    return {'ok': True, 'results': results, 'log': log}


@app.post('/lipsync/run')
def lipsync_run(req: LipSyncRequest):
    engine = req.engine.strip().lower()
    if engine == 'musetalk15' and not _detect_musetalk_ready():
        engine = 'latentsync15'
    if engine == 'latentsync15' and not _detect_latentsync_ready():
        raise HTTPException(status_code=503, detail='LatentSync 1.5/1.6 is missing checkpoints or env.')

    work = Path(tempfile.mkdtemp(prefix='v6_ls_'))
    try:
        vid_in = work / 'input.mp4'
        aud_in = work / 'input.wav'
        vid_out = work / 'output.mp4'
        vid_in.write_bytes(base64.b64decode(req.video_b64))
        aud_in.write_bytes(base64.b64decode(req.audio_b64))

        env = os.environ.copy()
        env['HF_ENDPOINT'] = 'https://hf-mirror.com'

        if engine == 'latentsync15':
            cfg_512 = LATENTSYNC_DIR / 'configs' / 'unet' / 'stage2_512.yaml'
            unet_cfg = 'configs/unet/stage2_512.yaml' if cfg_512.is_file() else 'configs/unet/stage2_efficient.yaml'
            cmd = [
                str(LATENTSYNC_PY), '-m', 'scripts.inference',
                '--unet_config_path', unet_cfg,
                '--inference_ckpt_path', 'checkpoints/latentsync_unet.pt',
                '--inference_steps', str(req.inference_steps),
                '--guidance_scale', str(req.guidance_scale),
                '--enable_deepcache',
                '--video_path', str(vid_in),
                '--audio_path', str(aud_in),
                '--video_out_path', str(vid_out),
            ]
            p = subprocess.run(cmd, cwd=str(LATENTSYNC_DIR), env=env, capture_output=True, text=True, timeout=420)
            if p.returncode != 0 or not vid_out.is_file():
                raise HTTPException(status_code=500, detail=f'LatentSync failed: {(p.stderr or p.stdout)[-1200:]}')
            return {
                'ok': True,
                'engine_used': 'latentsync16' if cfg_512.is_file() else 'latentsync15',
                'video_b64': base64.b64encode(vid_out.read_bytes()).decode('ascii'),
            }
        else:
            cfg_yaml = work / 'musetalk_task.yaml'
            cfg_yaml.write_text(f'task_0:\n  video_path: "{vid_in}"\n  audio_path: "{aud_in}"\n', encoding='utf-8')
            cmd = [
                str(LATENTSYNC_PY), '-m', 'scripts.inference',
                '--inference_config', str(cfg_yaml),
                '--result_dir', str(work / 'mt_out'),
                '--unet_model_path', 'models/musetalkV15/unet.pth',
                '--unet_config', 'models/musetalkV15/musetalk.json',
                '--version', 'v15',
            ]
            p = subprocess.run(cmd, cwd=str(MUSETALK_DIR), env=env, capture_output=True, text=True, timeout=240)
            candidates = list((work / 'mt_out').rglob('*.mp4')) if (work / 'mt_out').exists() else []
            if p.returncode != 0 or not candidates:
                raise HTTPException(status_code=500, detail=f'MuseTalk 1.5 failed: {(p.stderr or p.stdout)[-1200:]}')
            return {
                'ok': True,
                'engine_used': 'musetalk15',
                'video_b64': base64.b64encode(candidates[0].read_bytes()).decode('ascii'),
            }
    finally:
        shutil.rmtree(work, ignore_errors=True)


@app.post('/lipsync/run_batch')
def lipsync_run_batch(req: LipSyncBatchRequest):
    """Single-load GPU batch LatentSync-1.6 with DeepCache (loads 5GB UNet ONCE for the entire chapter!)."""
    if not _detect_latentsync_ready():
        raise HTTPException(status_code=503, detail='LatentSync 1.5/1.6 is missing checkpoints or env.')
    work = Path(tempfile.mkdtemp(prefix='v6_ls_batch_'))
    try:
        jobs = []
        for idx, it in enumerate(req.items):
            v_in = work / f'in_{idx:03d}.mp4'
            a_in = work / f'in_{idx:03d}.wav'
            v_out = work / f'out_{idx:03d}.mp4'
            v_in.write_bytes(base64.b64decode(it.video_b64))
            a_in.write_bytes(base64.b64decode(it.audio_b64))
            jobs.append({'id': it.id, 'video_in': str(v_in), 'audio_in': str(a_in), 'video_out': str(v_out)})

        cfg_512 = LATENTSYNC_DIR / 'configs' / 'unet' / 'stage2_512.yaml'
        unet_cfg = 'configs/unet/stage2_512.yaml' if cfg_512.is_file() else 'configs/unet/stage2_efficient.yaml'
        manifest = work / 'ls_manifest.json'
        manifest.write_text(json.dumps({
            'unet_cfg': unet_cfg,
            'inference_steps': req.inference_steps,
            'guidance_scale': req.guidance_scale,
            'jobs': jobs,
            'temp_root': str(work / 'tmp'),
        }), encoding='utf-8')

        worker_code = r"""
import json, os, sys, time, torch
from omegaconf import OmegaConf
from diffusers import AutoencoderKL, DDIMScheduler
from accelerate.utils import set_seed
from latentsync.models.unet import UNet3DConditionModel
from latentsync.pipelines.lipsync_pipeline import LipsyncPipeline
from latentsync.whisper.audio2feature import Audio2Feature
from DeepCache import DeepCacheSDHelper

spec = json.loads(open(sys.argv[1], encoding='utf-8').read())
config = OmegaConf.load(spec['unet_cfg'])
dtype = torch.float16
t0 = time.time()
scheduler = DDIMScheduler.from_pretrained('configs')
whisper_path = 'checkpoints/whisper/small.pt' if config.model.cross_attention_dim == 768 else 'checkpoints/whisper/tiny.pt'
audio_encoder = Audio2Feature(model_path=whisper_path, device='cuda', num_frames=config.data.num_frames, audio_feat_length=config.data.audio_feat_length)
vae = AutoencoderKL.from_pretrained('/root/v6_studio/MuseTalk/models/sd-vae', torch_dtype=dtype)
vae.config.scaling_factor = 0.18215
vae.config.shift_factor = 0
unet, _ = UNet3DConditionModel.from_pretrained(OmegaConf.to_container(config.model), 'checkpoints/latentsync_unet.pt', device='cpu')
unet = unet.to(dtype=dtype)
pipeline = LipsyncPipeline(vae=vae, audio_encoder=audio_encoder, unet=unet, scheduler=scheduler).to('cuda')
helper = DeepCacheSDHelper(pipe=pipeline)
helper.set_params(cache_interval=3, cache_branch_id=0)
helper.enable()
set_seed(1247)
print(f'LOADED LatentSync-1.6 + DeepCache in {time.time()-t0:.1f}s', flush=True)

for idx, j in enumerate(spec['jobs']):
    ts = time.time()
    tdir = os.path.join(spec['temp_root'], f'job_{idx:03d}')
    os.makedirs(tdir, exist_ok=True)
    try:
        pipeline(
            video_path=j['video_in'],
            audio_path=j['audio_in'],
            video_out_path=j['video_out'],
            num_frames=config.data.num_frames,
            num_inference_steps=spec['inference_steps'],
            guidance_scale=spec['guidance_scale'],
            weight_dtype=dtype,
            width=config.data.resolution,
            height=config.data.resolution,
            mask_image_path=config.data.mask_image_path,
            temp_dir=tdir,
        )
        print(f'  [{idx+1}/{len(spec["jobs"])}] {j["id"]} synced in {time.time()-ts:.1f}s', flush=True)
    except Exception as exc:
        import shutil as _sh
        print(f'  [{idx+1}/{len(spec["jobs"])}] {j["id"]} fallback to raw video ({exc})', flush=True)
        _sh.copyfile(j['video_in'], j['video_out'])
"""
        worker_py = work / 'run_ls_batch.py'
        worker_py.write_text(worker_code, encoding='utf-8')
        env = os.environ.copy()
        env['HF_ENDPOINT'] = 'https://hf-mirror.com'
        env['PYTHONPATH'] = str(LATENTSYNC_DIR)
        timeout_sec = max(600, 180 + len(jobs) * 180)
        p = subprocess.run([str(LATENTSYNC_PY), '-u', str(worker_py), str(manifest)], cwd=str(LATENTSYNC_DIR), env=env,
                           capture_output=True, text=True, timeout=timeout_sec)
        if p.returncode != 0:
            raise HTTPException(status_code=500, detail=f'LatentSync batch failed: {(p.stderr or p.stdout)[-1200:]}')

        results = []
        for j in jobs:
            op = Path(j['video_out'])
            if not op.is_file():
                raise HTTPException(status_code=500, detail=f'Missing synced video for {j["id"]}')
            results.append({'id': j['id'], 'video_b64': base64.b64encode(op.read_bytes()).decode('ascii')})
        return {
            'ok': True,
            'engine_used': 'latentsync16_deepcache' if cfg_512.is_file() else 'latentsync15_deepcache',
            'results': results,
            'log': p.stdout[-800:],
        }
    finally:
        shutil.rmtree(work, ignore_errors=True)


@app.post('/lipsync/musetalk_batch')
def lipsync_musetalk_batch(req: LipSyncBatchRequest):
    """Blazing-fast single-load batch MuseTalk 1.5 using /dev/shm RAM disk to eliminate slow PNG disk I/O!"""
    if not _detect_musetalk_ready():
        raise HTTPException(status_code=503, detail='MuseTalk 1.5 weights not ready.')
    shm_base = '/dev/shm' if Path('/dev/shm').is_dir() else None
    work = Path(tempfile.mkdtemp(prefix='v6_mt_batch_', dir=shm_base))
    try:
        yaml_lines = []
        jobs = []
        for idx, it in enumerate(req.items):
            v_in = work / f'in_{idx:03d}.mp4'
            a_in = work / f'in_{idx:03d}.wav'
            v_in.write_bytes(base64.b64decode(it.video_b64))
            a_in.write_bytes(base64.b64decode(it.audio_b64))
            task_key = f'task_{idx:03d}'
            yaml_lines.append(f'{task_key}:\n  video_path: "{v_in}"\n  audio_path: "{a_in}"\n  result_name: "out_{idx:03d}.mp4"\n')
            jobs.append({'id': it.id, 'out_name': f'out_{idx:03d}.mp4'})

        cfg_yaml = work / 'tasks.yaml'
        cfg_yaml.write_text(''.join(yaml_lines), encoding='utf-8')
        res_dir = work / 'results'
        res_dir.mkdir(parents=True, exist_ok=True)

        env = os.environ.copy()
        env['HF_ENDPOINT'] = 'https://hf-mirror.com'
        env['PYTHONPATH'] = str(MUSETALK_DIR)
        cmd = [
            str(LATENTSYNC_PY), '-u', '-m', 'scripts.inference',
            '--inference_config', str(cfg_yaml),
            '--result_dir', str(res_dir),
            '--unet_model_path', 'models/musetalkV15/unet.pth',
            '--unet_config', 'models/musetalkV15/musetalk.json',
            '--whisper_dir', 'models/whisper',
            '--vae_type', 'sd-vae',
            '--ffmpeg_path', '/usr/bin',
            '--use_float16',
            '--version', 'v15',
            '--batch_size', '16',
        ]
        p = subprocess.run(cmd, cwd=str(MUSETALK_DIR), env=env, capture_output=True, text=True, timeout=900)
        if p.returncode != 0:
            raise HTTPException(status_code=500, detail=f'MuseTalk 1.5 batch failed: {(p.stderr or p.stdout)[-1500:]}')

        results = []
        all_mp4s = {m.name: m for m in res_dir.rglob('*.mp4')}
        for j in jobs:
            found = all_mp4s.get(j['out_name'])
            if not found:
                stem = Path(j['out_name']).stem
                found = next((m for nm, m in all_mp4s.items() if stem in nm), None)
            if not found or not found.is_file():
                raise HTTPException(
                    status_code=500,
                    detail=f'Missing MuseTalk output for {j["id"]}. Found: {list(all_mp4s.keys())} | STDOUT: {(p.stdout or "")[-1000:]} | STDERR: {(p.stderr or "")[-500:]}',
                )
            results.append({'id': j['id'], 'video_b64': base64.b64encode(found.read_bytes()).decode('ascii')})
        return {
            'ok': True,
            'engine_used': 'musetalk15_batch',
            'results': results,
            'log': (p.stdout or '')[-800:],
        }
    finally:
        shutil.rmtree(work, ignore_errors=True)
