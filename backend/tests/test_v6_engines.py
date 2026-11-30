"""Unit tests for v6.0 Decoupled Acting Speech, Dual-Engine LipSync, and Broadcast Mastering."""
import base64
import json
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

BACKEND = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(BACKEND))

import lipsync_engine
import mastering
import speech_engine


def _make_tone_video(path: Path, freq_hz: int, amp: float, dur: float = 2.0):
    subprocess.run([
        'ffmpeg', '-y',
        '-f', 'lavfi', '-i', f'color=c=0x1e293b:s=320x180:r=24:d={dur}',
        '-f', 'lavfi', '-i', f'sine=frequency={freq_hz}:sample_rate=48000:duration={dur}',
        '-af', f'volume={amp}',
        '-c:v', 'libx264', '-preset', 'ultrafast', '-c:a', 'aac', '-b:a', '128k',
        str(path),
    ], check=True, capture_output=True)


class TestV6Engines(unittest.TestCase):
    def test_tone_to_acting_profile_mapping(self):
        fear = speech_engine.tone_to_acting_profile('极度恐惧结巴发抖')
        self.assertGreater(fear['emoVector'][3], 0.8)  # afraid index=3
        self.assertEqual(fear['emotion'], 'fearful')

        rage = speech_engine.tone_to_acting_profile('怨毒绝望嘶吼')
        self.assertGreater(rage['emoVector'][1], 0.8)  # angry index=1
        self.assertEqual(rage['emotion'], 'angry')

        cocky = speech_engine.tone_to_acting_profile('狂傲幽默嚣张')
        self.assertGreater(cocky['emoVector'][0], 0.4)  # happy index=0

        emperor = speech_engine.tone_to_acting_profile('帝王威严沉稳')
        self.assertGreater(emperor['emoVector'][7], 0.6)  # calm index=7

    def test_speech_engine_indextts2_and_cache(self):
        with tempfile.TemporaryDirectory() as td:
            tmp = Path(td)
            ref = tmp / 'ref.wav'
            subprocess.run([
                'ffmpeg', '-y', '-f', 'lavfi', '-i', 'sine=frequency=440:sample_rate=48000:duration=1.2',
                '-c:a', 'pcm_s16le', str(ref),
            ], check=True, capture_output=True)
            fake_wav_b64 = base64.b64encode(ref.read_bytes()).decode('ascii')

            eng = speech_engine.SpeechEngine(tmp / 'cache', v6_studio_url='http://127.0.0.1:18200')
            mock_resp = mock.MagicMock()
            mock_resp.read.return_value = json.dumps({'ok': True, 'audio_b64': fake_wav_b64}).encode('utf-8')
            mock_resp.__enter__.return_value = mock_resp

            with mock.patch('urllib.request.urlopen', return_value=mock_resp) as m_open:
                r1 = eng.synthesize('没人比我更懂面壁！', character_id='lin_feng', ref_audio=ref, tone='狂傲霸气')
                self.assertFalse(r1['cached'])
                self.assertGreater(r1['duration'], 0.8)
                self.assertEqual(m_open.call_count, 1)

                # Second identical call hits SHA-256 cache without network call
                r2 = eng.synthesize('没人比我更懂面壁！', character_id='lin_feng', ref_audio=ref, tone='狂傲霸气')
                self.assertTrue(r2['cached'])
                self.assertEqual(m_open.call_count, 1)

    def test_lipsync_dual_engine_and_inner_bypass(self):
        with tempfile.TemporaryDirectory() as td:
            tmp = Path(td)
            vid = tmp / 'shot.mp4'
            wav = tmp / 'act.wav'
            _make_tone_video(vid, 300, 0.2, dur=2.0)
            subprocess.run([
                'ffmpeg', '-y', '-f', 'lavfi', '-i', 'sine=frequency=440:sample_rate=48000:duration=1.4',
                '-c:a', 'pcm_s16le', str(wav),
            ], check=True, capture_output=True)

            ls = lipsync_engine.LipSyncEngine('http://127.0.0.1:18200', default_engine='latentsync15')
            self.assertEqual(ls.default_engine, 'latentsync15')
            self.assertIn('musetalk15', ls.VALID_ENGINES)

            # Inner monologue bypasses LipSync cleanly and preserves closed lips
            out_inner = tmp / 'inner.mp4'
            res_inner = ls.sync_shot(vid, wav, out_inner, is_inner_monologue=True)
            self.assertEqual(res_inner['engine'], 'inner_mux_bypass')
            self.assertTrue(out_inner.is_file())

            # Mock cloud LatentSync / MuseTalk response
            mock_resp = mock.MagicMock()
            mock_resp.read.return_value = json.dumps({
                'ok': True,
                'engine_used': 'musetalk15',
                'video_b64': base64.b64encode(vid.read_bytes()).decode('ascii'),
            }).encode('utf-8')
            mock_resp.__enter__.return_value = mock_resp

            out_mt = tmp / 'mt.mp4'
            with mock.patch('urllib.request.urlopen', return_value=mock_resp):
                res_mt = ls.sync_shot(vid, wav, out_mt, engine='musetalk15')
            self.assertEqual(res_mt['engine'], 'musetalk15')
            self.assertTrue(out_mt.is_file())

    def test_mastering_collapses_loudness_jump_and_adds_bgm(self):
        with tempfile.TemporaryDirectory() as td:
            tmp = Path(td)
            loud = tmp / 'loud.mp4'
            quiet = tmp / 'quiet.mp4'
            # Create 18dB loudness disparity between two adjacent shots
            _make_tone_video(loud, 500, 0.85, dur=2.2)
            _make_tone_video(quiet, 500, 0.08, dur=2.2)
            out = tmp / 'mastered.mp4'
            shots = [
                {'dialogue': '测试响亮镜头', 'sceneId': 'press_conference_hall', 'disableTightCut': True},
                {'dialogue': '测试微弱镜头', 'sceneId': 'trisolaris_frozen_snowfield', 'disableTightCut': True},
            ]
            telemetry = mastering.master_shots_to_video([loud, quiet], shots, out, tight_cut=False, enable_bgm=True)
            self.assertTrue(out.is_file())
            self.assertGreater(telemetry['beforeLufsSpanDb'], 12.0)
            self.assertLess(telemetry['afterLufsSpanDb'], 2.5)


if __name__ == '__main__':
    unittest.main()
