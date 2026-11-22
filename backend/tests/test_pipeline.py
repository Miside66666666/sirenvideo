"""Automated regression tests for the short-drama storyboard, audio/subtitle, naming, and concurrency pipeline."""
import json
import sqlite3
import subprocess
import sys
import tempfile
import unittest
from contextlib import closing
from pathlib import Path

BACKEND_DIR = Path(__file__).resolve().parent.parent
if str(BACKEND_DIR) not in sys.path:
    sys.path.insert(0, str(BACKEND_DIR))

import catalog
import chapters
import idempotency
import media
import passage_video
import storyboard


SAMPLE_CHARS = [
    {'id': 'lin_feng', 'name': '林枫', 'appearance': '年轻东亚男性，黑发、金丝眼镜、深色现代西装。'},
    {'id': 'taylor', 'name': '泰勒', 'appearance': '六十岁美国官员，银灰短发、深灰西装。'},
    {'id': 'major_general', 'name': '少将', 'appearance': '五十岁军方将领，橄榄绿军官常服。'},
]


class StoryboardRegressionTests(unittest.TestCase):
    def test_clean_dialogue_strips_narrative_attribution(self):
        raw = (
            '在我看来，你们这些精英，还有我那个老爹，都是一群沙雕。\n'
            '观察着在座所有人不忿的神情，林枫继续道，“也别先不满，这不是轻视，是我直观性的感觉。'
        )
        cleaned = storyboard._clean_dialogue(raw)
        self.assertNotIn('观察着在座所有人', cleaned)
        self.assertNotIn('林枫继续道', cleaned)
        self.assertIn('也别先不满', cleaned)

    def test_sanitize_non_dialogue_prompt_preserves_negation(self):
        prompt = '写实电影风，5秒镜头。众人闭唇聆听不开口，主角大声咆哮后紧握双拳。'
        fixed = storyboard._sanitize_non_dialogue_prompt(prompt)
        self.assertIn('闭唇聆听不开口', fixed)
        self.assertNotIn('不紧抿嘴唇', fixed)
        self.assertNotIn('咆哮', fixed)

    def test_rejects_multi_speaker_merged_dialogue(self):
        current = '“等等！你不能这么做！”“做不做是我的自由，这里是自由的国度。”'
        payload = {
            'shots': [{
                'source': current,
                'scene': '现代闭门会议室，冷白顶光，欧美政商精英围坐',
                'prompt': '写实电影风，5秒镜头。双人过肩镜头拍两人争执。',
                'voiceType': 'dialogue',
                'dialogue': '等等！你不能这么做！”做不做是我的自由，这里是自由的国度。',
                'tone': '激动争辩',
                'narration': '',
                'transition': 'cut',
                'characterId': 'lin_feng',
                'duration': 5,
            }]
        }
        with self.assertRaises(storyboard.StoryboardError) as ctx:
            storyboard.validate_shots(payload, current, False, SAMPLE_CHARS)
        self.assertEqual(ctx.exception.detail.get('reason'), 'multi_speaker_dialogue')

    def test_rejects_silent_empty_shot(self):
        current = '林枫结束和自己老爹的电话，走入会议室，气定神闲地在主位坐下。'
        payload = {
            'shots': [{
                'source': current,
                'scene': '现代闭门会议室，冷白顶光，欧美政商精英围坐',
                'prompt': '写实电影风，5秒镜头。全景缓推，林枫推门走进会议室坐到主位。',
                'voiceType': 'narration',
                'dialogue': '',
                'tone': '',
                'narration': '',
                'transition': 'cut',
                'characterId': 'lin_feng',
                'duration': 5,
            }]
        }
        with self.assertRaises(storyboard.StoryboardError) as ctx:
            storyboard.validate_shots(payload, current, False, SAMPLE_CHARS)
        self.assertEqual(ctx.exception.detail.get('reason'), 'silent_shot')

    def test_reconcile_speaker_prevents_misattribution(self):
        current = (
            '“请问，泰勒先生，这是否意味着，面壁者具有世袭性质？”\n'
            '“我非常清楚，老爹。”\n'
            '“多余的废话就不必在这里大谈特谈，我们是为了拯救人类，找到对抗三体人的办法才聚集在这里。”\n'
            '“谁都可以，只要不是你，你根本没有这个能力！”\n'
            '没过多久就有CIA的人荷枪实弹的赶到，把那名少将给迅速带走。'
        )
        payload = {
            'shots': [
                {
                    'source': '“请问，泰勒先生，这是否意味着，面壁者具有世袭性质？”',
                    'scene': '新闻发布厅，冷白顶光，记者席人群密集',
                    'prompt': '写实电影风，5秒镜头。近景跟拍记者举手发问。',
                    'voiceType': 'dialogue',
                    'dialogue': '请问，泰勒先生，这是否意味着，面壁者具有世袭性质？',
                    'tone': '急切质问',
                    'narration': '',
                    'transition': 'cut',
                    'characterId': 'taylor',
                    'duration': 5,
                },
                {
                    'source': '“我非常清楚，老爹。”',
                    'scene': '安静的书房走廊，暖白灯光，林枫独自接电话',
                    'prompt': '写实电影风，5秒镜头。特写林枫握着手机回应。',
                    'voiceType': 'dialogue',
                    'dialogue': '我非常清楚，老爹。',
                    'tone': '沉稳坚定',
                    'narration': '',
                    'transition': 'cut',
                    'characterId': 'taylor',
                    'duration': 5,
                },
                {
                    'source': '“多余的废话就不必在这里大谈特谈，我们是为了拯救人类，找到对抗三体人的办法才聚集在这里。”',
                    'scene': '现代闭门会议室，窗外冷白月光，欧美政商精英围坐',
                    'prompt': '写实电影风，6秒镜头。中近景一名与会精英起身打断发言。',
                    'voiceType': 'dialogue',
                    'dialogue': '多余的废话就不必在这里大谈特谈，我们是为了拯救人类，找到对抗三体人的办法才聚集在这里。',
                    'tone': '不满打断',
                    'narration': '',
                    'transition': 'cut',
                    'characterId': 'lin_feng',
                    'duration': 6,
                },
                {
                    'source': '“谁都可以，只要不是你，你根本没有这个能力！”',
                    'scene': '现代闭门会议室，冷白顶光，欧美政商精英围坐',
                    'prompt': '写实电影风，5秒镜头。近景少将怒指林枫斥责。',
                    'voiceType': 'dialogue',
                    'dialogue': '谁都可以，只要不是你，你根本没有这个能力！',
                    'tone': '轻蔑怒斥',
                    'narration': '',
                    'transition': 'cut',
                    'characterId': 'lin_feng',
                    'duration': 5,
                },
                {
                    'source': '没过多久就有CIA的人荷枪实弹的赶到，把那名少将给迅速带走。',
                    'scene': '现代闭门会议室，冷白顶光，CIA特工冲入',
                    'prompt': '写实电影风，5秒镜头。近景两名武装特工一左一右反扣少将双臂架起拖向门口。',
                    'voiceType': 'inner',
                    'dialogue': '',
                    'tone': '冷笑戏谑',
                    'narration': '杀鸡儆猴这一招，果然好使！',
                    'transition': 'cut',
                    'characterId': '',
                    'duration': 5,
                },
            ]
        }
        shots = storyboard.validate_shots(payload, current, False, SAMPLE_CHARS)
        self.assertEqual(shots[0]['characterId'], '')
        self.assertEqual(shots[1]['characterId'], 'lin_feng')
        self.assertEqual(shots[2]['characterId'], '')
        self.assertNotIn('月光', shots[2]['scene'])
        self.assertEqual(shots[3]['characterId'], 'major_general')
        self.assertEqual(shots[4]['characterId'], 'major_general')
        self.assertEqual(shots[4]['voiceType'], 'inner')
        self.assertGreaterEqual(shots[2]['duration'], 6)


class MediaAndPipelineTests(unittest.TestCase):
    def test_ass_wrapping_and_styles(self):
        with tempfile.TemporaryDirectory() as tmp:
            ass_path = Path(tmp) / 'test.ass'
            long_line = '当那个一身皱巴巴的西服领带，戴着一顶礼帽，外表瘦小苍白的ETO破壁人与泰勒接触时，林枫知道，他等待已久的时机已经到来。'
            media.write_ass(
                ass_path,
                [
                    {'start': 0.1, 'end': 4.8, 'text': long_line, 'style': 'Narration'},
                    {'start': 5.1, 'end': 9.8, 'text': '（内心）噗，这帮人还真以为自己在演特摄片。', 'style': 'Inner'},
                ],
                1056, 608,
            )
            content = ass_path.read_text(encoding='utf-8-sig')
            self.assertIn('WrapStyle: 0', content)
            self.assertIn('Style: Inner,', content)
            self.assertIn('Style: Narration,', content)
            self.assertIn(r'\N', content)
            self.assertIn(',Inner,,0,0,0,,（内心）', content)

    def test_workflow_chinese_shot_naming_and_duration(self):
        tpl = json.loads((BACKEND_DIR / 'sample' / 'workflow.json').read_text(encoding='utf-8'))
        roles = media.workflow_roles(tpl)
        wf = media.make_workflow(
            tpl, roles, {'prompt': '测试镜头', 'name': '第2章第3个片段第04镜头'},
            None, 'abc123', 42, duration=6,
        )
        self.assertEqual(wf[roles['save']]['inputs']['filename_prefix'], 'video/santi_abc123/第2章第3个片段第04镜头')
        dur_nodes = [
            n['inputs']['value'] for n in wf.values()
            if n.get('class_type') == 'PrimitiveFloat' and 'duration' in n.get('_meta', {}).get('title', '').lower()
        ]
        self.assertEqual(dur_nodes, [6.0])

    def test_detect_speech_end_trims_trailing_silence(self):
        with tempfile.TemporaryDirectory() as tmp:
            clip = Path(tmp) / 'speech_then_silence.mp4'
            subprocess.run(
                [
                    'ffmpeg', '-y', '-nostdin', '-loglevel', 'error',
                    '-f', 'lavfi', '-i', 'color=c=black:s=320x180:d=5:r=24',
                    '-f', 'lavfi', '-i', 'sine=frequency=440:duration=1.5',
                    '-f', 'lavfi', '-i', 'anullsrc=r=48000:cl=stereo:d=3.5',
                    '-filter_complex', '[1:a][2:a]concat=n=2:v=0:a=1[a]',
                    '-map', '0:v', '-map', '[a]', '-t', '5',
                    '-c:v', 'libx264', '-preset', 'ultrafast', '-c:a', 'aac', str(clip),
                ],
                check=True,
            )
            trimmed = media.detect_speech_end(clip, max_duration=5.0, min_duration=2.4, tail_pad=0.45)
            self.assertLessEqual(trimmed, 2.6)
            self.assertGreaterEqual(trimmed, 2.3)

    def test_chapter_automator_parallel_and_catalog_wal(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            cat = catalog.Catalog(root, BACKEND_DIR / 'sample', None)
            with closing(sqlite3.connect(cat.database)) as db:
                mode = db.execute('PRAGMA journal_mode').fetchone()[0]
            self.assertEqual(mode.lower(), 'wal')
            automator = passage_video.ChapterAutomator(cat.chapters, None)
            self.assertGreaterEqual(automator.executor._max_workers, 2)
            automator.executor.shutdown(wait=False)
            # Verify ledger reuse works end-to-end
            dummy = root / 'dummy.mp4'
            dummy.write_bytes(b'ftypmp42' + b'\x00' * 32)
            fp = idempotency.build_fingerprint('i2v', 'prompt', 1, 5, 'fast')
            act1, _ = cat.ledger.acquire(fp, 'client-1')
            self.assertEqual(act1, 'run')
            cat.ledger.mark_ready(fp, dummy)
            act2, rec2 = cat.ledger.acquire(fp, 'client-2')
            self.assertEqual(act2, 'reuse')
            self.assertEqual(rec2['hits'], 1)


if __name__ == '__main__':
    unittest.main()
