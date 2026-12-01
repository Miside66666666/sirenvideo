"""Broadcast-grade Cinema Audio Mastering & Tight-Cut Engine (v6.0 Level-1 Post-Production).

Provides zero-GPU local post-production for short-drama passages and full chapters:
1. Band-pass vocal activity detection (280-3400Hz) resilient against snow wind & crowd ambience.
2. Smart tight-cut that removes dead-air freezes (>0.24s head / >0.36s tail) while preserving natural breath.
3. Two-pass EBU R128 per-shot loudness normalization (-16.0 LUFS, TP -1.5 dBFS, LRA 7 LU) + vocal polish,
   collapsing inter-shot loudness jumps from ~19 dB down to < 1.0 dB.
4. Procedural dual/multi-mood cinematic underscore with scene-switch Sub-Boom transitions and FFmpeg
   sidechain ducking (BGM automatically yields under dialogue and swells gently in cut pauses).
5. Re-timed high-contrast short-drama ASS subtitles and gentle cinema unsharp polish.
"""
from __future__ import annotations
import json
import math
import os
import re
import shutil
import subprocess
import tempfile
import wave
from pathlib import Path
try:
    import numpy as np
except ImportError:  # pragma: no cover
    np = None
try:
    from scipy.signal import butter, sosfiltfilt
except ImportError:  # pragma: no cover
    butter = None
    sosfiltfilt = None

import fonts
import media


def _require_dsp():
    if np is None or butter is None or sosfiltfilt is None:
        raise RuntimeError('音频母带与配乐引擎需要安装 numpy 和 scipy：pip install -r backend/requirements.txt')


MOOD_PROFILES = {
    'press_conference_hall': 'tension_pulse',
    'press_audience_seats': 'tension_pulse',
    'press_plaza': 'tension_pulse',
    'war_room_main': 'boardroom_suspense',
    'hq_corridor': 'boardroom_suspense',
    'macro_quantum_lab': 'scifi_mystery',
    'trisolaris_frozen_snowfield': 'epic_snowfield',
    'lin_feng_villa_dining': 'boardroom_suspense',
    'washington_cafe_window': 'tension_pulse',
}


def _run_ffmpeg(cmd, cwd=None):
    resolved = [media.ffmpeg_bin(), *cmd[1:]] if cmd and cmd[0] == 'ffmpeg' else list(cmd)
    proc = subprocess.run(
        resolved,
        cwd=str(cwd) if cwd else None,
        capture_output=True,
        text=True,
        encoding='utf-8',
        errors='replace',
    )
    if proc.returncode != 0:
        raise RuntimeError(f'FFmpeg mastering error:\n{proc.stderr[-1000:]}')
    return proc


def detect_vocal_bounds(mp4: Path, work_dir: Path):
    """Detect active vocal speech window via adaptive 280-3400Hz RMS envelope."""
    _require_dsp()
    wav = work_dir / f'vad_{mp4.stem}_{abs(hash(str(mp4))) % 100000}.wav'
    _run_ffmpeg([
        'ffmpeg', '-y', '-i', str(mp4), '-ac', '1', '-ar', '16000',
        '-af', 'highpass=f=280,lowpass=f=3400', '-f', 'wav', str(wav),
    ])
    try:
        with wave.open(str(wav), 'rb') as wf:
            sr = wf.getframerate()
            raw = np.frombuffer(wf.readframes(wf.getnframes()), dtype=np.int16).astype(np.float32) / 32768.0
    finally:
        wav.unlink(missing_ok=True)
    dur = len(raw) / float(sr or 16000)
    hop = int(sr * 0.02)
    win = int(sr * 0.04)
    if len(raw) < win:
        return 0.0, dur, dur
    rms = np.array([
        math.sqrt(float(np.mean(raw[i:i + win] ** 2)) + 1e-12)
        for i in range(0, len(raw) - win, hop)
    ])
    p95 = float(np.percentile(rms, 95))
    p15 = float(np.percentile(rms, 15))
    thresh = max(0.012, p15 * 2.2, p95 * 0.18)
    active = np.where(rms >= thresh)[0]
    if len(active) < 5:
        return 0.0, dur, dur
    return max(0.0, active[0] * 0.02), min(dur, active[-1] * 0.02 + 0.04), dur


def measure_loudnorm_pass1(mp4: Path, ss: float = 0.0, trim_dur: float = None, target_lufs: float = -16.0):
    """Run FFmpeg pass-1 EBU R128 loudness analysis with vocal highpass & light compression."""
    cmd = [media.ffmpeg_bin()]
    if ss > 0.005:
        cmd.extend(['-ss', f'{ss:.3f}'])
    if trim_dur and trim_dur > 0.1:
        cmd.extend(['-t', f'{trim_dur:.3f}'])
    cmd.extend([
        '-i', str(mp4),
        '-af', (
            f'highpass=f=75,'
            f'acompressor=threshold=-20dB:ratio=2.4:attack=8:release=120:makeup=1.5,'
            f'loudnorm=I={target_lufs:.1f}:TP=-1.5:LRA=7:print_format=json'
        ),
        '-f', 'null', '-',
    ])
    proc = subprocess.run(cmd, capture_output=True, text=True, encoding='utf-8', errors='replace')
    matches = re.findall(r'\{[^{}]*"input_i"[^{}]*\}', proc.stderr, re.S)
    if not matches:
        return None
    try:
        return json.loads(matches[-1])
    except Exception:
        return None


def build_loudnorm_filter(ln_stats, trim_dur: float, target_lufs: float = -16.0, is_inner: bool = False):
    """Build deterministic pass-2 linear loudnorm + vocal polish filter chain."""
    reverb = 'aecho=0.8:0.7:42:0.16,' if is_inner else ''
    fade_out_st = max(0.0, trim_dur - 0.08)
    if ln_stats and ln_stats.get('input_i') not in (None, '-inf', 'inf'):
        return (
            f'aformat=sample_rates=48000:channel_layouts=stereo,'
            f'highpass=f=75,{reverb}'
            f'acompressor=threshold=-20dB:ratio=2.4:attack=8:release=120:makeup=1.5,'
            f'loudnorm=I={target_lufs:.1f}:TP=-1.5:LRA=7:linear=true:'
            f'measured_I={ln_stats["input_i"]}:measured_LRA={ln_stats["input_lra"]}:'
            f'measured_TP={ln_stats["input_tp"]}:measured_thresh={ln_stats["input_thresh"]}:'
            f'offset={ln_stats["target_offset"]},'
            f'afade=t=in:st=0:d=0.05,afade=t=out:st={fade_out_st:.3f}:d=0.08'
        )
    return (
        f'aformat=sample_rates=48000:channel_layouts=stereo,'
        f'highpass=f=75,{reverb}'
        f'loudnorm=I={target_lufs:.1f}:TP=-1.5:LRA=7,'
        f'afade=t=in:st=0:d=0.05,afade=t=out:st={fade_out_st:.3f}:d=0.08'
    )


def generate_cinematic_bgm(total_dur: float, segments, out_wav: Path):
    """Synthesize a film-grade multi-mood stereo ambient score aligned to scene segments.

    segments: list of (start_sec, end_sec, mood_name)
    mood_name in {'tension_pulse', 'boardroom_suspense', 'scifi_mystery', 'epic_snowfield'}
    """
    sr = 48000
    n = int((total_dur + 1.5) * sr)
    t = np.arange(n, dtype=np.float64) / sr
    rng = np.random.default_rng(2026)

    def warm_pad(freqs, amps, lfo_rate=0.11, detune=0.0025):
        left = np.zeros(n, dtype=np.float64)
        right = np.zeros(n, dtype=np.float64)
        for f, a in zip(freqs, amps):
            ph1 = rng.uniform(0, 2 * np.pi)
            ph2 = rng.uniform(0, 2 * np.pi)
            mod = 1.0 + 0.16 * np.sin(2 * np.pi * lfo_rate * t + ph1)
            s_l = (np.sin(2 * np.pi * f * (1 - detune) * t + ph1)
                   + 0.30 * np.sin(2 * np.pi * 2 * f * (1 - detune) * t + ph1)
                   + 0.09 * np.sin(2 * np.pi * 3 * f * t + ph2))
            s_r = (np.sin(2 * np.pi * f * (1 + detune) * t + ph2)
                   + 0.30 * np.sin(2 * np.pi * 2 * f * (1 + detune) * t + ph2)
                   + 0.09 * np.sin(2 * np.pi * 3 * f * t + ph1))
            left += a * mod * s_l
            right += a * mod * s_r
        return np.stack([left, right], axis=1)

    beds = {}
    needed = {m for _, _, m in (segments or [(0.0, total_dur, 'boardroom_suspense')])}

    if 'tension_pulse' in needed:
        bed = warm_pad([73.42, 110.00, 146.83, 220.00, 261.63], [0.28, 0.20, 0.14, 0.08, 0.04], lfo_rate=0.14)
        bp = np.mod(t, 0.625)  # 96 BPM subtle heartbeat
        pulse = 0.14 * np.exp(-bp * 14.0) * (1.0 - np.exp(-bp * 220.0)) * np.sin(2 * np.pi * 73.42 * t)
        bed[:, 0] += pulse
        bed[:, 1] += pulse * 0.96
        beds['tension_pulse'] = bed

    if 'boardroom_suspense' in needed:
        bed = warm_pad([65.41, 98.00, 130.81, 196.00, 233.08], [0.28, 0.21, 0.13, 0.08, 0.04], lfo_rate=0.09)
        bp = np.mod(t, 0.85)
        pulse = 0.09 * np.exp(-bp * 10.0) * (1.0 - np.exp(-bp * 180.0)) * np.sin(2 * np.pi * 65.41 * t)
        bed[:, 0] += pulse
        bed[:, 1] += pulse
        beds['boardroom_suspense'] = bed

    if 'scifi_mystery' in needed:
        bed = warm_pad([61.74, 92.50, 123.47, 185.00, 277.18], [0.26, 0.18, 0.14, 0.09, 0.045], lfo_rate=0.08)
        beds['scifi_mystery'] = bed

    if 'epic_snowfield' in needed:
        bed = warm_pad([55.00, 82.41, 110.00, 130.81, 164.81, 246.94], [0.34, 0.24, 0.16, 0.10, 0.07, 0.035], lfo_rate=0.07)
        noise = rng.standard_normal((n, 2))
        sos_air = butter(3, [350, 1400], btype='band', fs=sr, output='sos')
        bed += sosfiltfilt(sos_air, noise, axis=0) * 0.022
        beds['epic_snowfield'] = bed

    score = np.zeros((n, 2), dtype=np.float64)
    transitions = []
    if not segments:
        segments = [(0.0, total_dur, 'boardroom_suspense')]

    # Merge adjacent identical moods
    merged = []
    for st, en, mood in segments:
        if merged and merged[-1][2] == mood:
            merged[-1] = (merged[-1][0], en, mood)
        else:
            merged.append((st, en, mood))

    xf = 1.4
    for idx, (st, en, mood) in enumerate(merged):
        w = np.ones(n, dtype=np.float64)
        if idx > 0:
            ramp_in = np.clip((t - (st - xf * 0.5)) / xf, 0.0, 1.0)
            w *= 0.5 - 0.5 * np.cos(np.pi * ramp_in)
            transitions.append(st)
        if idx < len(merged) - 1:
            ramp_out = np.clip((t - (en - xf * 0.5)) / xf, 0.0, 1.0)
            w *= 1.0 - (0.5 - 0.5 * np.cos(np.pi * ramp_out))
        score += beds[mood] * w[:, None]

    # Cinema sub-boom impact on major mood/location transitions
    for sw in transitions:
        dt = t - sw
        mask = dt >= 0
        if np.any(mask):
            tb = dt[mask]
            f_sweep = 42.0 + 58.0 * np.exp(-tb * 4.5)
            phase_b = 2 * np.pi * np.cumsum(f_sweep) / sr
            boom = 0.40 * np.exp(-tb * 1.8) * (1.0 - np.exp(-tb * 180.0)) * np.sin(phase_b)
            score[mask, 0] += boom
            score[mask, 1] += boom

    sos_lp = butter(4, 2400, btype='low', fs=sr, output='sos')
    score = sosfiltfilt(sos_lp, score, axis=0)
    fi = np.clip(t / 1.0, 0.0, 1.0)
    fo = np.clip((total_dur - t) / 1.8, 0.0, 1.0)
    score *= (fi * fo)[:, None]
    peak = float(np.max(np.abs(score)) + 1e-9)
    score = score / peak * 0.20
    pcm = np.clip(score * 32767.0, -32767, 32767).astype(np.int16)
    with wave.open(str(out_wav), 'wb') as wf:
        wf.setnchannels(2)
        wf.setsampwidth(2)
        wf.setframerate(sr)
        wf.writeframes(pcm.tobytes())
    return out_wav


def master_shots_to_video(
    sources,
    shots,
    target: Path,
    *,
    tight_cut: bool = True,
    enable_bgm: bool = True,
    cinema_polish: bool = True,
    cinema_letterbox: bool = True,
    target_lufs: float = -16.0,
    subtitle_font_size: int = 30,
    lcut_enabled: bool = None,
):
    """Assemble and master a sequence of shot MP4s into a broadcast-grade short-drama MP4.

    Returns a telemetry dict summarizing duration savings and loudness convergence.
    """
    use_lcut = (os.environ.get('LCUT_ENABLED', '0') == '1') if lcut_enabled is None else bool(lcut_enabled)
    target = Path(target)
    target.parent.mkdir(parents=True, exist_ok=True)
    work = Path(tempfile.mkdtemp(prefix='master_v6_'))
    try:
        processed = []
        shot_meta_list = []
        cues = []
        mood_segments = []
        cursor = 0.0
        raw_total = 0.0
        in_lufs_list = []
        out_lufs_list = []
        width, height = 1024, 576

        for idx, src in enumerate(sources):
            src = Path(src)
            shot = shots[idx] if shots and idx < len(shots) else {}
            meta = media.probe(src, 'stream=codec_type,width,height:format=duration')
            if idx == 0:
                vs = next(st for st in meta['streams'] if st['codec_type'] == 'video')
                width, height = vs['width'] // 2 * 2, vs['height'] // 2 * 2
            has_audio = any(st['codec_type'] == 'audio' for st in meta['streams'])
            raw_dur = float(meta.get('format', {}).get('duration', 0) or 0)
            raw_total += raw_dur

            dialogue = (shot.get('dialogue') or '').strip()
            narration = '' if dialogue else (shot.get('narration') or '').strip()
            is_inner = (shot.get('voiceType') == 'inner')
            is_broll = str(shot.get('sceneId') or '').lower().startswith(('broll_', 'concept_', 'vision_'))
            is_native_inner = is_inner and (not is_broll) and bool(shot.get('nativeInnerAudio'))
            use_tts_voiceover = bool(narration and not dialogue and not is_native_inner)

            tts_file = None
            tts_dur = 0.0
            if use_tts_voiceover:
                tts_voice = 'yunxi' if is_inner else 'yunjian'
                tts_file = media.synthesize_narration(
                    narration,
                    work / f'vo_{idx + 1:02d}.mp3',
                    tone=shot.get('tone', ''),
                    voice=tts_voice,
                    inner=is_inner,
                )
                if tts_file and tts_file.is_file():
                    tts_dur = float(media.probe(tts_file, 'format=duration').get('format', {}).get('duration', 0) or 0)

            if use_tts_voiceover and tts_file and tts_dur > 0.2:
                trim_ss = 0.0
                trim_dur = max(2.8, min(raw_dur, tts_dur + 0.55))
                sp_start, sp_end = 0.12, min(trim_dur - 0.12, 0.12 + tts_dur)
            elif has_audio and tight_cut and not shot.get('disableTightCut'):
                sp_start, sp_end, _ = detect_vocal_bounds(src, work)
                lead_pad = 0.14
                tail_pad = 0.65 if idx == len(sources) - 1 else 0.28
                trim_ss = max(0.0, sp_start - lead_pad) if sp_start > 0.22 else 0.0
                trim_end = min(raw_dur, sp_end + tail_pad) if (raw_dur - sp_end) > 0.36 else raw_dur
                trim_dur = max(1.8, min(raw_dur - trim_ss, trim_end - trim_ss))
            else:
                sp_start, sp_end = 0.08, max(0.5, raw_dur - 0.08)
                trim_ss, trim_dur = 0.0, raw_dur

            polish_vf = 'unsharp=5:5:0.42:3:3:0.14,eq=contrast=1.03:saturation=1.04,' if cinema_polish else ''
            vf = (
                f'fps=24,scale={width}:{height}:force_original_aspect_ratio=decrease:force_divisible_by=2,'
                f'pad={width}:{height}:(ow-iw)/2:(oh-ih)/2,setsar=1,{polish_vf}format=yuv420p'
            )

            clip_out = work / f'clip_{idx + 1:02d}.mp4'
            cmd = ['ffmpeg', '-y']
            if trim_ss > 0.005:
                cmd.extend(['-ss', f'{trim_ss:.3f}'])
            cmd.extend(['-t', f'{trim_dur:.3f}', '-i', str(src)])

            if use_tts_voiceover and tts_file and tts_dur > 0.2:
                # Use crisp post-production Edge-TTS voiceover (mute raw H3 audio so accidental H3 babble never leaks
                # underneath narration; the cinematic BGM bed provides clean room ambience below).
                cmd.extend(['-i', str(tts_file)])
                max_tts = max(1.0, trim_dur - 0.28)
                tempo = f'atempo={min(1.35, tts_dur / max_tts):.3f},' if tts_dur > max_tts + 0.05 else ''
                os_fx = 'highpass=f=120,lowpass=f=7600,aecho=0.8:0.7:40:0.16,' if is_inner else 'highpass=f=100,'
                fade_st = max(0.0, trim_dur - 0.10)
                fc = (
                    f'[0:v:0]{vf}[vout];'
                    f'[1:a:0]aformat=sample_rates=48000:channel_layouts=stereo,{tempo}{os_fx}'
                    f'loudnorm=I={target_lufs:.1f}:TP=-1.5:LRA=7,adelay=120|120,apad,atrim=duration={trim_dur:.3f},asetpts=PTS-STARTPTS,'
                    f'afade=t=in:st=0:d=0.08,afade=t=out:st={fade_st:.3f}:d=0.10,alimiter=limit=0.92[aout]'
                )
                cmd.extend(['-filter_complex', fc, '-map', '[vout]', '-map', '[aout]'])
            elif not has_audio or shot.get('muteAudio') or (not dialogue and not narration):
                # Pure silent acting beats mute raw H3 vocal channel so H3 never leaks random babbling; BGM carries tension.
                cmd.extend(['-f', 'lavfi', '-i', f'anullsrc=r=48000:cl=stereo:d={trim_dur:.3f}',
                            '-map', '0:v:0', '-map', '1:a:0', '-vf', vf])
            else:
                ln = measure_loudnorm_pass1(src, trim_ss, trim_dur, target_lufs=target_lufs)
                if ln and ln.get('input_i') not in (None, '-inf', 'inf'):
                    try:
                        in_lufs_list.append(float(ln['input_i']))
                    except ValueError:
                        pass
                af = build_loudnorm_filter(ln, trim_dur, target_lufs=target_lufs, is_inner=is_inner)
                cmd.extend(['-vf', vf, '-af', af])

            cmd.extend([
                *media.video_encoder_args('final'), '-pix_fmt', 'yuv420p',
                '-c:a', 'aac', '-b:a', '192k', '-ar', '48000', '-ac', '2',
                str(clip_out),
            ])
            _run_ffmpeg(cmd)
            actual_dur = float(media.probe(clip_out, 'format=duration')['format']['duration'])
            shot_meta_list.append({
                'path': clip_out,
                'dur': actual_dur,
                'hasDialogue': bool(dialogue),
                'hasSpeech': bool(dialogue or (use_tts_voiceover and tts_file)),
            })

            # Record normalized clip loudness for telemetry
            pr_o = subprocess.run([media.ffmpeg_bin(), '-i', str(clip_out), '-af', 'ebur128=peak=true', '-f', 'null', '-'],
                                  capture_output=True, text=True, encoding='utf-8', errors='replace')
            mo = re.findall(r'I:\s*(-?\d+(?:\.\d+)?)\s*LUFS', pr_o.stderr)
            if mo:
                out_lufs_list.append(float(mo[-1]))

            text = dialogue or narration
            if text and not shot.get('postRendered'):
                style = 'Dialogue' if dialogue else ('Inner' if is_inner else 'Narration')
                disp = re.sub(r'^[（(]\s*内心\s*[）)]\s*', '', text) if style == 'Inner' else text
                sub_s = max(0.04, sp_start - trim_ss)
                sub_e = min(actual_dur - 0.04, max(sub_s + 0.45, sp_end - trim_ss + 0.08))
                cues.extend(media.split_subtitle_cues(disp, cursor + sub_s, cursor + sub_e, style=style, max_units=13.0))

            sid = str(shot.get('sceneId', '') or '').lower()
            if sid in MOOD_PROFILES:
                mood = MOOD_PROFILES[sid]
            elif sid.startswith(('broll_', 'concept_', 'vision_')):
                mood = 'tension_pulse' if any(k in sid for k in ('007', 'exhaust', 'protest', 'crowd', 'crisis')) else 'scifi_mystery'
            else:
                mood = 'boardroom_suspense'
            mood_segments.append((cursor, cursor + actual_dur, mood))
            processed.append(clip_out)
            cursor += actual_dur

        lcut_applied = 0
        if use_lcut and len(processed) >= 2:
            # Optional L-cut: for dialogue -> silent/reaction shot pairs, extend up to 1.5s of dialogue audio tail
            # across the visual cut while gently ducking the reaction shot's ambience during the overlap.
            for idx_lc in range(len(processed) - 1):
                cur_m = shot_meta_list[idx_lc]
                nxt_m = shot_meta_list[idx_lc + 1]
                if not cur_m['hasDialogue'] or nxt_m['hasSpeech']:
                    continue
                overlap = round(min(1.5, cur_m['dur'] * 0.25, nxt_m['dur'] * 0.45), 2)
                if overlap < 0.35:
                    continue
                tail_wav = work / f'lcut_tail_{idx_lc:02d}.wav'
                _run_ffmpeg([
                    'ffmpeg', '-y', '-ss', f'{max(0.0, cur_m["dur"] - overlap):.3f}',
                    '-i', str(cur_m['path']), '-vn', '-ar', '48000', '-ac', '2',
                    '-af', f'afade=t=out:st={max(0.0, overlap - 0.18):.3f}:d=0.18',
                    str(tail_wav),
                ])
                patched_next = work / f'clip_{idx_lc + 2:02d}_lcut.mp4'
                fc_lc = (
                    f"[0:a]aformat=sample_rates=48000:channel_layouts=stereo,"
                    f"volume='if(lt(t,{overlap:.3f}),0.25,1.0)':eval=frame[amb];"
                    f"[1:a]aformat=sample_rates=48000:channel_layouts=stereo,apad,atrim=duration={nxt_m['dur']:.3f}[tail];"
                    f"[amb][tail]amix=inputs=2:duration=first:dropout_transition=0:normalize=0[aout]"
                )
                _run_ffmpeg([
                    'ffmpeg', '-y', '-i', str(nxt_m['path']), '-i', str(tail_wav),
                    '-filter_complex', fc_lc, '-map', '0:v:0', '-map', '[aout]',
                    '-c:v', 'copy', '-c:a', 'aac', '-b:a', '192k', '-ar', '48000', '-ac', '2',
                    str(patched_next),
                ])
                processed[idx_lc + 1] = patched_next
                nxt_m['path'] = patched_next
                lcut_applied += 1

        concat_list = work / 'concat.txt'
        concat_list.write_text('\n'.join(f"file '{p.as_posix()}'" for p in processed), encoding='utf-8')
        dry_mp4 = work / 'dry_master.mp4'
        _run_ffmpeg([
            'ffmpeg', '-y', '-f', 'concat', '-safe', '0', '-i', str(concat_list),
            '-c:v', 'copy', '-c:a', 'aac', '-b:a', '192k', str(dry_mp4),
        ])

        has_subs = False
        if cues:
            ass_path = work / 'subtitle.ass'
            media.write_ass(ass_path, cues, width, height, letterbox=cinema_letterbox)
            has_subs = True

        # Sleek 2.18:1 anamorphic theatrical letterbox: covers any accidental H3 native bottom white caption 100%
        # while giving our crisp ASS subtitles a pure jet-black cinema bar.
        lb_vf = ''
        if cinema_letterbox:
            bar_top = max(20, round(height * 0.055) // 2 * 2)
            bar_bot = max(56, round(height * 0.135) // 2 * 2)
            lb_vf = (
                f'drawbox=x=0:y=0:w=iw:h={bar_top}:color=black@1:t=fill,'
                f'drawbox=x=0:y=ih-{bar_bot}:w=iw:h={bar_bot}:color=black@1:t=fill'
            )

        final_tmp = work / 'final_master.mp4'
        v_steps = [step for step in (lb_vf, fonts.ass_filter('subtitle.ass') if has_subs else '') if step]
        v_filter = ','.join(v_steps) if v_steps else 'null'
        if enable_bgm and cursor > 1.5:
            bgm_wav = work / 'score.wav'
            generate_cinematic_bgm(cursor, mood_segments, bgm_wav)
            v_chain = f'[0:v]{v_filter}[vout]'
            fc = (
                '[0:a]aresample=48000,aformat=sample_fmts=fltp:channel_layouts=stereo,asplit=2[vox][vox_sc];'
                '[1:a]aresample=48000,aformat=sample_fmts=fltp:channel_layouts=stereo,volume=0.80[bgm_in];'
                '[bgm_in][vox_sc]sidechaincompress=threshold=0.025:ratio=6:attack=25:release=380:makeup=1[bgm_ducked];'
                '[vox][bgm_ducked]amix=inputs=2:duration=first:dropout_transition=2:normalize=0,'
                'alimiter=limit=0.89:level=disabled[aout];'
                + v_chain
            )
            _run_ffmpeg([
                'ffmpeg', '-y', '-i', str(dry_mp4), '-i', str(bgm_wav),
                '-filter_complex', fc, '-map', '[vout]', '-map', '[aout]',
                *media.video_encoder_args('final'), '-pix_fmt', 'yuv420p',
                '-c:a', 'aac', '-b:a', '192k', '-movflags', '+faststart', str(final_tmp),
            ], cwd=work)
        elif v_steps:
            _run_ffmpeg([
                'ffmpeg', '-y', '-i', str(dry_mp4), '-vf', v_filter,
                '-af', 'alimiter=limit=0.89:level=disabled',
                *media.video_encoder_args('final'), '-pix_fmt', 'yuv420p',
                '-c:a', 'aac', '-b:a', '192k', '-movflags', '+faststart', str(final_tmp),
            ], cwd=work)
        else:
            shutil.copyfile(dry_mp4, final_tmp)

        shutil.copyfile(final_tmp, target)
        in_span = round(max(in_lufs_list) - min(in_lufs_list), 2) if len(in_lufs_list) >= 2 else 0.0
        out_span = round(max(out_lufs_list) - min(out_lufs_list), 2) if len(out_lufs_list) >= 2 else 0.0
        return {
            'rawDuration': round(raw_total, 2),
            'masteredDuration': round(cursor, 2),
            'deadAirCutSec': round(max(0.0, raw_total - cursor), 2),
            'beforeLufsSpanDb': in_span,
            'afterLufsSpanDb': out_span,
            'targetLufs': target_lufs,
            'bgmEnabled': bool(enable_bgm),
            'tightCutEnabled': bool(tight_cut),
            'cinemaLetterbox': bool(cinema_letterbox),
            'lcutApplied': lcut_applied,
            'videoEncoder': 'h264_nvenc' if media.has_h264_nvenc() else 'libx264',
        }
    finally:
        shutil.rmtree(work, ignore_errors=True)


def _render_title_card_mp4(work: Path, idx: int, klabel: str, title: str, width: int, height: int, dur: float = 2.2) -> Path:
    """Render a sleek minimalist theatrical chapter title card with Sub-Boom audio sting."""
    from PIL import Image, ImageDraw, ImageFont

    img = Image.new('RGB', (width, height), (7, 9, 13))
    draw = ImageDraw.Draw(img)
    font_path = fonts.resolve_cjk_font(bold=True, required=True)
    f_small = ImageFont.truetype(font_path, max(18, round(height * 0.038)))
    f_big = ImageFont.truetype(font_path, max(30, round(height * 0.072)))

    # Centered chapter label + subtle gold accent rule + main chapter title
    bb1 = draw.textbbox((0, 0), klabel, font=f_small)
    w1, h1 = bb1[2] - bb1[0], bb1[3] - bb1[1]
    bb2 = draw.textbbox((0, 0), title, font=f_big)
    w2, h2 = bb2[2] - bb2[0], bb2[3] - bb2[1]

    cy = height // 2
    draw.text(((width - w1) // 2, cy - h1 - 24), klabel, font=f_small, fill=(196, 170, 118))
    rule_w = max(90, min(width // 3, max(w1, w2) // 2))
    draw.line([(width // 2 - rule_w // 2, cy - 6), (width // 2 + rule_w // 2, cy - 6)], fill=(196, 170, 118), width=2)
    draw.text(((width - w2) // 2, cy + 12), title, font=f_big, fill=(242, 245, 250))

    png = work / f'card_{idx:02d}.png'
    img.save(png)

    # Subtle cinematic Sub-Boom sting (55Hz -> 34Hz sweep + soft airy swell)
    sr = 48000
    n = int(sr * dur)
    t = np.linspace(0.0, dur, n, endpoint=False)
    freq = 58.0 * np.exp(-t * 0.9) + 28.0
    phase = 2.0 * np.pi * np.cumsum(freq) / sr
    env = np.minimum(1.0, t / 0.08) * np.exp(-t * 1.45)
    sig = 0.24 * np.sin(phase) * env + 0.05 * np.sin(2.0 * phase) * env
    pcm = np.clip(sig * 32767.0, -32767, 32767).astype('<i2')
    stereo = np.column_stack([pcm, pcm]).reshape(-1)
    wav = work / f'card_{idx:02d}.wav'
    with wave.open(str(wav), 'wb') as wf:
        wf.setnchannels(2)
        wf.setsampwidth(2)
        wf.setframerate(sr)
        wf.writeframes(stereo.tobytes())

    out_mp4 = work / f'card_{idx:02d}.mp4'
    fade_out = max(0.2, dur - 0.45)
    _run_ffmpeg([
        'ffmpeg', '-y', '-loop', '1', '-t', f'{dur:.2f}', '-i', str(png),
        '-i', str(wav),
        '-vf', f'fps=24,format=yuv420p,fade=t=in:st=0:d=0.40,fade=t=out:st={fade_out:.2f}:d=0.45',
        '-af', f'afade=t=in:st=0:d=0.05,afade=t=out:st={fade_out:.2f}:d=0.45',
        *media.video_encoder_args('final'), '-pix_fmt', 'yuv420p',
        '-c:a', 'aac', '-b:a', '192k', '-ar', '48000', '-ac', '2',
        '-shortest', str(out_mp4),
    ])
    return out_mp4


def merge_chapters_to_episode(chapter_entries, target: Path, *, include_title_cards: bool = True):
    """Merge multiple mastered chapters seamlessly into one continuous TV-drama episode MP4.

    chapter_entries: list of dicts {'path': Path, 'label': '第一章', 'title': '面壁替补者'}
    """
    target = Path(target)
    target.parent.mkdir(parents=True, exist_ok=True)
    work = Path(tempfile.mkdtemp(prefix='episode_merge_'))
    try:
        first_meta = media.probe(Path(chapter_entries[0]['path']), 'stream=codec_type,width,height')
        vs = next(st for st in first_meta['streams'] if st['codec_type'] == 'video')
        width, height = vs['width'] // 2 * 2, vs['height'] // 2 * 2

        segments = []
        total_dur = 0.0
        for idx, entry in enumerate(chapter_entries, 1):
            src = Path(entry['path'])
            if include_title_cards:
                card = _render_title_card_mp4(
                    work, idx, entry.get('label', f'第 {idx} 章'), entry.get('title', ''), width, height, dur=2.2,
                )
                segments.append(card)
                total_dur += 2.2
            dur = float(media.probe(src, 'format=duration').get('format', {}).get('duration', 0) or 0)
            norm_ch = work / f'chapter_{idx:02d}.mp4'
            fade_out = max(0.2, dur - 0.50)
            _run_ffmpeg([
                'ffmpeg', '-y', '-i', str(src),
                '-vf', f'fps=24,scale={width}:{height}:force_original_aspect_ratio=decrease:force_divisible_by=2,'
                       f'pad={width}:{height}:(ow-iw)/2:(oh-ih)/2,setsar=1,format=yuv420p,'
                       f'fade=t=in:st=0:d=0.40,fade=t=out:st={fade_out:.2f}:d=0.50',
                '-af', f'aformat=sample_rates=48000:channel_layouts=stereo,'
                       f'afade=t=in:st=0:d=0.25,afade=t=out:st={fade_out:.2f}:d=0.50',
                *media.video_encoder_args('final'), '-pix_fmt', 'yuv420p',
                '-c:a', 'aac', '-b:a', '192k', '-ar', '48000', '-ac', '2',
                str(norm_ch),
            ])
            segments.append(norm_ch)
            total_dur += dur

        concat_list = work / 'episode_concat.txt'
        concat_list.write_text('\n'.join(f"file '{p.as_posix()}'" for p in segments), encoding='utf-8')
        _run_ffmpeg([
            'ffmpeg', '-y', '-f', 'concat', '-safe', '0', '-i', str(concat_list),
            '-c:v', 'copy', '-c:a', 'aac', '-b:a', '192k', '-movflags', '+faststart',
            str(target),
        ])
        return {
            'chaptersMerged': len(chapter_entries),
            'episodeDuration': round(total_dur, 2),
            'outputPath': str(target),
            'sizeMB': round(target.stat().st_size / (1024 * 1024), 2),
        }
    finally:
        shutil.rmtree(work, ignore_errors=True)
