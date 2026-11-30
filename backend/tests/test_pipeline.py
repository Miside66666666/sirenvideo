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
import critic_qa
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
                    'prompt': '写实电影风，5秒镜头。近景跟拍记者面向泰勒举手发问。',
                    'voiceType': 'dialogue',
                    'dialogue': '请问，泰勒先生，这是否意味着，面壁者具有世袭性质？',
                    'tone': '急切质问',
                    'narration': '',
                    'transition': 'cut',
                    'characterId': '',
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
        # Regression: reporter asking Taylor + Taylor answering must keep Taylor as speaker!
        p4_src = '接下来，其他的记者陆续向泰勒询问各自的问题，泰勒的回答都是一致的。这，是计划的一部分！'
        self.assertEqual(
            storyboard._reconcile_speaker('taylor', '这，是计划的一部分！', p4_src, '泰勒回答', 'dialogue', SAMPLE_CHARS),
            'taylor',
        )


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

    def test_ref2v_workflow_attaches_ref_audio_and_h3_prompt(self):
        tpl = json.loads((BACKEND_DIR / 'sample' / 'workflow.json').read_text(encoding='utf-8'))
        roles = media.workflow_roles(tpl)
        shot = {
            'dialogue': '为什么走漏？那当然是因为ETO的人混在我们之中。',
            'h3Prompt': (
                'subject_definitions:\n'
                '<Subject 1> is Lin Feng from <Picture 1>.\n\n'
                'summary:\n[reference generation] Confrontation.\n\n'
                'retention_analysis:\n<Subject 1>: fully_preserved.\n\n'
                'detailed_description:\n[Shot 1] <Subject 1> (S1) says <d>[Chinese] 为什么走漏？</d>\n\n'
                'overall_soundscape:\nRoom tone.\n\nnon_diegetic_music:\nN/A'
            ),
        }
        prompt_with_aud = media.compose_h3_prompt(
            shot, '中文提示词', SAMPLE_CHARS[0], wf_mode='ref2v', first_frame=Path('a.png'), has_ref_audio=True,
        )
        self.assertIn('<Audio 1> is the voice-timbre reference', prompt_with_aud)
        self.assertIn('[reference generation + audio reference]', prompt_with_aud)
        wf = media.make_workflow(
            tpl, roles, {'prompt': prompt_with_aud, 'name': '第1章第1个片段第01镜头'},
            'lin_feng.jpg', 'run1', 7, mode='ref2v', duration=6, uploaded_audio='lin_feng_voice.wav',
        )
        h3_node = wf[roles['h3']]
        self.assertEqual(h3_node['class_type'], 'MiniMaxH3ReferenceToVideo')
        self.assertIn('ref_audios.ref_audio_1', h3_node['inputs'])
        audio_node_id = h3_node['inputs']['ref_audios.ref_audio_1'][0]
        self.assertEqual(wf[audio_node_id]['class_type'], 'LoadAudio')
        self.assertEqual(wf[audio_node_id]['inputs']['audio'], 'lin_feng_voice.wav')
        # Verify dual-image scene reference (<Picture 1> char + <Picture 2> scene) and Z-Image T2I workflow
        wf_dual = media.make_workflow(
            tpl, roles, {'prompt': prompt_with_aud, 'name': '第3章第1个片段第01镜头'},
            'lin_feng.jpg', 'run2', 8, mode='ref2v', duration=6,
            uploaded_audio='lin_feng_voice.wav', extra_ref_images=['scene_war_room_main.png'],
        )
        self.assertIn('ref_images.ref_image_1', wf_dual[roles['h3']]['inputs'])
        self.assertIn('ref_images.ref_image_2', wf_dual[roles['h3']]['inputs'])
        z_wf = media.make_zimage_workflow('modern conference room', width=1344, height=768, seed=123)
        self.assertEqual(z_wf['28']['inputs']['unet_name'], 'z_image_turbo_bf16.safetensors')
        self.assertEqual(z_wf['3']['inputs']['steps'], 8)

    def test_split_subtitle_cues_and_preserve_raw_dialogue_tail(self):
        cues = media.split_subtitle_cues(
            '有问题的请排队举手，不然我只能请你们离开这里。', 0.1, 6.1, style='Dialogue', max_units=14.0,
        )
        self.assertEqual(len(cues), 2)
        self.assertEqual(cues[0]['text'], '有问题的请排队举手，')
        self.assertEqual(cues[1]['text'], '不然我只能请你们离开这里。')
        self.assertAlmostEqual(cues[0]['end'], cues[1]['start'], places=1)
        # Verify assemble_shots preserves a 6.5s speaking clip even if shot.duration is 6s
        with tempfile.TemporaryDirectory() as tmp:
            src = Path(tmp) / 'raw_65s.mp4'
            out = Path(tmp) / 'out.mp4'
            subprocess.run(
                [
                    'ffmpeg', '-y', '-nostdin', '-loglevel', 'error',
                    '-f', 'lavfi', '-i', 'color=c=black:s=320x180:d=6.5:r=24',
                    '-f', 'lavfi', '-i', 'sine=frequency=440:duration=6.4',
                    '-map', '0:v', '-map', '1:a', '-t', '6.5',
                    '-c:v', 'libx264', '-preset', 'ultrafast', '-c:a', 'aac', str(src),
                ],
                check=True,
            )
            passage_video.assemble_shots(
                [src], out,
                shots=[{'dialogue': '有问题的请排队举手，不然我只能请你们离开这里。', 'duration': 6, 'voiceType': 'dialogue'}],
                shot_seconds=5, trim_dead_air=True,
            )
            out_dur = float(media.probe(out, 'format=duration')['format']['duration'])
            self.assertGreaterEqual(out_dur, 6.4)

    def test_v5_extract_assets_and_auto_generate_missing_refs(self):
        # 1. Test structured scenes & newCharacters extraction and deduplication
        raw = {
            'scenes': [
                {'id': 'UN_Hall_Main', 'name': '联合国大会厅', 'prompt': 'Photorealistic wide interior of UN assembly hall, empty, no people'},
                {'id': 'un_hall_main', 'name': '重复场景', 'prompt': 'Duplicate should be ignored'},
            ],
            'newCharacters': [
                {'id': 'luo_ji', 'name': '罗辑', 'appearance': '三十岁东亚男性，微乱黑发、深灰风衣', 'portraitPrompt': 'Studio portrait of Luo Ji, plain gray background'},
                {'id': 'lin_feng', 'name': '林枫', 'appearance': '已存在角色应跳过', 'portraitPrompt': 'skip'},
            ],
            'shots': [],
        }
        scenes, new_chars = storyboard.extract_v5_assets(raw, existing_characters=SAMPLE_CHARS)
        self.assertEqual(len(scenes), 1)
        self.assertEqual(scenes[0]['id'], 'un_hall_main')
        self.assertEqual(len(new_chars), 1)
        self.assertEqual(new_chars[0]['id'], 'luo_ji')

        # 2. Test PassageJobManager.ensure_v5_assets calls media.generate_ref_image only for missing assets
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            cat = catalog.Catalog(root, BACKEND_DIR / 'sample', None)
            mgr = passage_video.PassageJobs(
                cat.chapters, None, BACKEND_DIR / 'sample', 'http://127.0.0.1:18188', ledger=cat.ledger,
            )
            calls = []
            orig_gen = media.generate_ref_image
            def fake_gen(base, prompt, target, width=1344, height=768, seed=None, prefix='t2i/ref'):
                calls.append((base, target.name, width, height, prompt))
                target.parent.mkdir(parents=True, exist_ok=True)
                target.write_bytes(b'\x89PNG\r\n\x1a\n' + b'\x00' * 5000)
                return target
            media.generate_ref_image = fake_gen
            try:
                draft = {
                    'scenes': scenes,
                    'newCharacters': new_chars,
                    'shots': [{'sceneId': 'un_hall_main', 'characterId': 'luo_ji', 'scene': '联合国大会厅'}],
                }
                res1 = mgr.ensure_v5_assets('santi', draft)
                self.assertEqual(res1['generatedScenes'], ['un_hall_main'])
                self.assertEqual(res1['generatedCharacters'], ['luo_ji'])
                self.assertEqual(len(calls), 2)
                # Second call should skip both because files now exist and character has imageUrl
                res2 = mgr.ensure_v5_assets('santi', draft)
                self.assertEqual(res2['generatedScenes'], [])
                self.assertEqual(res2['generatedCharacters'], [])
                self.assertEqual(len(calls), 2)
                # Verify assets_summary exposes the newly generated scene & character
                summary = cat.chapters.assets_summary('santi')
                self.assertTrue(any(s['id'] == 'un_hall_main' for s in summary['scenes']))
                luo = next((c for c in summary['characters'] if c['id'] == 'luo_ji'), None)
                self.assertIsNotNone(luo)
                self.assertIsNotNone(luo['imageUrl'])
            finally:
                media.generate_ref_image = orig_gen

    def test_critic_qa_five_tools_attribution_and_hitl(self):
        # Verify engine capabilities and deterministic rule attribution on <0.45 face failure + static motion
        caps = critic_qa.engine_capabilities()
        self.assertEqual(caps['face_similarity']['threshold'], 0.45)
        self.assertIn('motion_dynamics', caps)
        fake_report = {
            'shotIndex': 1,
            'passed': False,
            'overallScore': 42,
            'failedChecks': ['face_similarity', 'asr_completeness', 'motion_dynamics'],
            'checks': {
                'face_similarity': {'score': 0.31, 'threshold': 0.45, 'passed': False},
                'asr_completeness': {'score': 0.55, 'threshold': 0.72, 'passed': False, 'tailTruncated': True},
                'motion_dynamics': {'score': 2.1, 'threshold': 6.0, 'passed': False},
            },
        }
        shot = {'index': 1, 'prompt': '会议室远景人物站立', 'h3Prompt': 'detailed_description:\n[Shot 1] Wide shot.', 'duration': 5}
        attr = critic_qa.diagnose_and_rewrite(fake_report, shot, agent=None)
        self.assertEqual(attr['action'], 'increase_duration')
        self.assertEqual(attr['suggestedDuration'], 6)
        self.assertIn('人脸相似度偏低', attr['rootCause'])
        self.assertIn('[Critic Fix]', attr['revisedH3Prompt'])

        # Run real OpenCV/FFmpeg 5-tool check on a synthetic static black clip -> must flag motion_dynamics
        with tempfile.TemporaryDirectory() as tmp:
            clip = Path(tmp) / 'static_shot.mp4'
            subprocess.run(
                [
                    'ffmpeg', '-y', '-nostdin', '-loglevel', 'error',
                    '-f', 'lavfi', '-i', 'color=c=black:s=320x180:d=3:r=24',
                    '-f', 'lavfi', '-i', 'sine=frequency=440:duration=3',
                    '-c:v', 'libx264', '-preset', 'ultrafast', '-c:a', 'aac', str(clip),
                ],
                check=True,
            )
            rep = critic_qa.inspect_shot(clip, shot={'index': 1, 'dialogue': '测试台词是否被截断', 'duration': 3})
            self.assertFalse(rep['passed'])
            self.assertIn('motion_dynamics', rep['failedChecks'])
            self.assertTrue(rep['checks']['asr_completeness']['tailTruncated'])

        # Verify _sanitize_h3_character_traits strips stray glasses/ from non-glasses characters only
        tpl = 'retention_analysis:\n<Subject 1>: exact face, hairstyle, glasses/wardrobe from <Picture 1>.'
        guard = {'name': '警卫', 'appearance': '寸头短发，深藏青执勤西装'}
        lin = {'name': '林枫', 'appearance': '黑发、金丝眼镜、深色西装'}
        self.assertNotIn('glasses', media._sanitize_h3_character_traits(tpl, guard).lower())
        self.assertIn('glasses', media._sanitize_h3_character_traits(tpl, lin).lower())


if __name__ == '__main__':
    unittest.main()
