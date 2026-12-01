"""Stage 1 / 3 / 4 / 6 / 7 / 8 unit tests for Story-Rework v7 upgrades."""
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

BACKEND_DIR = Path(__file__).resolve().parent.parent
if str(BACKEND_DIR) not in sys.path:
    sys.path.insert(0, str(BACKEND_DIR))

import chapters
import critic_qa
import fonts
import keyframe
import media
import resource_monitor
import storyboard


class V7Stage1To4Tests(unittest.TestCase):
    def test_fonts_resolution_and_ass_filter(self):
        font_path = fonts.resolve_cjk_font(bold=False, required=True)
        self.assertTrue(Path(font_path).is_file())
        self.assertTrue(bool(fonts.resolve_cjk_font_name()))
        filt = fonts.ass_filter('subtitle.ass')
        self.assertTrue(filt.startswith('ass=subtitle.ass'))

    def test_resource_monitor_sample_and_query(self):
        with tempfile.TemporaryDirectory() as tmp:
            mon = resource_monitor.ResourceMonitor(Path(tmp), scheduler=None, interval_sec=1.0)
            pt = mon.sample_once()
            self.assertIn('ts', pt)
            self.assertIn('lanes', pt)
            q = mon.query()
            self.assertEqual(q['summary']['sampleCount'], 1)
            self.assertTrue((Path(tmp) / 'utilization.jsonl').is_file())

    def test_cer_normalization_arabic_numerals_and_tags(self):
        self.assertEqual(critic_qa.normalize_cn_text('3体！'), '三体')
        self.assertEqual(critic_qa.normalize_cn_text('<|zh|><|NEUTRAL|>23岁的林枫'), '二十三岁的林枫')
        self.assertEqual(critic_qa.char_error_rate('三体人已经到了', '3体人已经到了。'), 0.0)
        self.assertAlmostEqual(critic_qa.char_error_rate('一二三四五六七八九十', '一二三四五六七八九零'), 0.1, places=3)

    def test_check_text_overlay_detects_burned_subtitles_vs_clean(self):
        with tempfile.TemporaryDirectory() as tmp:
            clean_mp4 = Path(tmp) / 'clean.mp4'
            sub_mp4 = Path(tmp) / 'burned_sub.mp4'
            # Generate clean dark gradient video (2.0s)
            subprocess.run(
                [
                    media.ffmpeg_bin(), '-y', '-nostdin', '-loglevel', 'error',
                    '-f', 'lavfi', '-i', 'color=c=#182030:s=640x360:d=2.0:r=24',
                    '-c:v', 'libx264', '-preset', 'ultrafast', '-pix_fmt', 'yuv420p', str(clean_mp4),
                ],
                check=True,
            )
            # Generate video with burned-in white Chinese subtitle using drawtext
            font_path = fonts.resolve_cjk_font(bold=False, required=True)
            esc_font = font_path.replace('\\', '/').replace(':', r'\:')
            subprocess.run(
                [
                    media.ffmpeg_bin(), '-y', '-nostdin', '-loglevel', 'error',
                    '-f', 'lavfi', '-i', 'color=c=#182030:s=640x360:d=2.0:r=24',
                    '-vf', f"drawtext=fontfile='{esc_font}':text='这是硬烧录测试字幕内容':fontcolor=white:fontsize=28:x=(w-text_w)/2:y=h-56",
                    '-c:v', 'libx264', '-preset', 'ultrafast', '-pix_fmt', 'yuv420p', str(sub_mp4),
                ],
                check=True,
            )

            res_clean = critic_qa.check_text_overlay(clean_mp4, interval_sec=0.5)
            res_sub = critic_qa.check_text_overlay(sub_mp4, interval_sec=0.5)
            self.assertTrue(res_clean['passed'], f'Clean video false positive: {res_clean}')
            self.assertFalse(res_sub['passed'], f'Burned subtitle not detected: {res_sub}')
            self.assertGreaterEqual(len(res_sub['hits']), 2)

            # Also verify rapidocr/custom_ocr consecutive-frame filtering:
            # single isolated frame hit must be filtered out; 2 consecutive frames must fail
            calls = {'n': 0}

            def _single_hit(_frame):
                calls['n'] += 1
                return [{'box': [10, 300, 300, 340], 'text': '偶发闪字', 'conf': 0.9}] if calls['n'] == 2 else []

            res_transient = critic_qa.check_text_overlay(clean_mp4, interval_sec=0.5, ocr_fn=_single_hit)
            self.assertTrue(res_transient['passed'])

            res_persist = critic_qa.check_text_overlay(
                clean_mp4, interval_sec=0.5,
                ocr_fn=lambda _f: [{'box': [10, 300, 300, 340], 'text': '持续硬字幕', 'conf': 0.88}],
            )
            self.assertFalse(res_persist['passed'])
            self.assertEqual(res_persist['engine'], 'custom_ocr')


class V7Stage8StoryboardHardeningTests(unittest.TestCase):
    def test_dialogue_split_and_h3_duration_snap(self):
        long_line = '多余的废话就不必在这里大谈特谈，我们是为了拯救人类，找到对抗三体人的办法才聚集在这里。'
        parts = storyboard.split_long_dialogue(long_line, max_chars=28)
        self.assertGreaterEqual(len(parts), 2)
        for p in parts:
            self.assertLessEqual(len(p), 31)
        # Verify H3 17k+5 frame snap
        for sec in (5.0, 5.5, 6.2, 8.0, 12.0):
            snapped = storyboard.snap_h3_duration(sec)
            frames = round(snapped * 24)
            self.assertEqual(frames % 17, 5, f'{sec} -> {snapped}s ({frames} frames) not 17k+5')
            self.assertGreaterEqual(snapped, 5.0)
            self.assertLessEqual(snapped, 15.0)

    def test_dialogue_fidelity_and_adjacent_camera_dedup(self):
        ok, ratio, _ = storyboard.check_dialogue_fidelity('这，是计划的一部分！', '泰勒平静地说：“这，是计划的一部分！”')
        self.assertTrue(ok)
        self.assertEqual(ratio, 1.0)
        ok_bad, ratio_bad, _ = storyboard.check_dialogue_fidelity('完全凭空捏造的台词内容', '泰勒沉默地看着窗外的雪原。')
        self.assertFalse(ok_bad)
        self.assertLess(ratio_bad, 0.5)

        shots = [
            {'action': '俯身撑桌', 'camera': 'push_in', 'shotScale': 'close'},
            {'action': '俯身撑桌', 'camera': 'push_in', 'shotScale': 'close'},
        ]
        storyboard._enforce_shot_diversity(shots)
        self.assertNotEqual(shots[0]['camera'], shots[1]['camera'])
        self.assertTrue(shots[1].get('cameraAutoAdjusted'))

    def test_glasses_dynamic_and_no_typography_trigger(self):
        bare_char = {'id': 'beethoven', 'name': '贝多芬', 'appearance': '蓬松灰发、穿深色礼服的欧洲男子'}
        glass_char = {'id': 'lin_feng', 'name': '林枫', 'appearance': '23岁黑发、戴细金丝眼镜的青年'}
        p_bare = media.compose_h3_prompt({'dialogue': '我不相信你的计划。'}, '中近景镜头', bare_char, wf_mode='ref2v', first_frame=Path('a.png'))
        p_glass = media.compose_h3_prompt({'dialogue': '计划已经开始了。'}, '中近景镜头', glass_char, wf_mode='ref2v', first_frame=Path('a.png'))
        self.assertNotIn('glasses', p_bare.lower())
        self.assertIn('glasses', p_glass.lower())
        self.assertNotIn('typography', media._ensure_no_text_rule('Clean shot, zero typography.').lower())

    def test_passage_split_and_qa_turn_preservation_guards(self):
        # 1. Passage splitter must NOT sever an opening challenge quote from the immediate speaker-reveal reaction
        sample_ch = (
            '林枫坐在高脚椅上慷慨激昂地讲完了自己的宏电子储能计划。' * 18 + '\n'
            '但记者里，还是冒出了不和谐的声音。\n'
            '“这并不能确保消灭三体舰队，先生。”\n'
            '林枫挑了挑眉头，循着声音看去，入目的是一位金发碧眼的女记者。\n'
            '“女士，那么你有消灭三体舰队的计划？”林枫问。\n'
            '“这……没有。”\n'
            '林枫横了对方一眼。\n'
            '“那你叽叽歪歪什么？没人比我更懂面壁！”\n'
            + '全场记者一片哗然，纷纷低头速记现场对话。' * 18
        )
        pieces = chapters.passages(sample_ch, target=720)
        # Ensure "这并不能确保消灭三体舰队，先生。" and "循着声音看去" land in the SAME passage!
        paired = any(('这并不能确保消灭三体舰队' in p['text']) and ('循着声音看去' in p['text']) for p in pieces)
        self.assertTrue(paired, f'Opening challenge was severed across passage boundary: {[len(p["text"]) for p in pieces]}')

        chars = [{'id': 'lin_feng', 'name': '林枫', 'appearance': '23岁戴金丝眼镜'}]

        # 2. validate_shots must reject dropping a final spoken dialogue line even if >78% covered
        p1_text = (
            '林枫微笑着走上发布台，环视全场记者，从容地抛出了明日新闻头条。' * 4 + '\n'
            '“只要计划顺利，这些电能将会成为击溃三体舰队的强大战略助力！”\n'
            '但记者里还是冒出了不和谐的声音。\n'
            '“这并不能确保消灭三体舰队，先生。”'
        )
        bad_tail_payload = {
            'shots': [
                {
                    'source': '林枫微笑着走上发布台，环视全场记者，从容地抛出了明日新闻头条。',
                    'scene': '新闻发布厅', 'prompt': '中景林枫走上发布台环视全场记者。',
                    'voiceType': 'inner', 'dialogue': '', 'narration': '今天把大招全放出来。',
                    'transition': 'cut', 'characterId': 'lin_feng', 'duration': 5,
                },
                {
                    'source': '“只要计划顺利，这些电能将会成为击溃三体舰队的强大战略助力！”',
                    'scene': '新闻发布厅', 'prompt': '近景林枫挥手演说神采飞扬。',
                    'voiceType': 'dialogue', 'dialogue': '只要计划顺利，这些电能将击溃三体舰队！', 'narration': '',
                    'transition': 'cut', 'characterId': 'lin_feng', 'duration': 6,
                },
            ]
        }
        with self.assertRaises(storyboard.StoryboardError) as ctx_tail:
            storyboard.validate_shots(bad_tail_payload, p1_text, False, chars)
        self.assertEqual(ctx_tail.exception.detail.get('reason'), 'missed_tail_dialogue')

        # 3. validate_shots must reject skipping an opponent's reply sandwiched between two same-speaker shots
        p2_text = (
            '林枫挑眉看向那位金发女记者。\n'
            '“女士，那么你有消灭三体舰队的计划？”林枫问。\n'
            '“这……没有。”\n'
            '女记者话语卡壳，林枫横了对方一眼。\n'
            '“那你叽叽歪歪什么？没人比我更懂面壁！”'
        )
        dropped_turn_payload = {
            'shots': [
                {
                    'source': '“女士，那么你有消灭三体舰队的计划？”林枫问。',
                    'scene': '新闻发布厅', 'prompt': '近景林枫挑眉反问台下记者。',
                    'voiceType': 'dialogue', 'dialogue': '女士，那么你有消灭三体舰队的计划？', 'narration': '',
                    'transition': 'cut', 'characterId': 'lin_feng', 'duration': 5,
                },
                {
                    'source': '“那你叽叽歪歪什么？没人比我更懂面壁！”',
                    'scene': '新闻发布厅', 'prompt': '特写林枫冷笑挥手驳斥。',
                    'voiceType': 'dialogue', 'dialogue': '那你叽叽歪歪什么？没人比我更懂面壁！', 'narration': '',
                    'transition': 'cut', 'characterId': 'lin_feng', 'duration': 6,
                },
            ]
        }
        with self.assertRaises(storyboard.StoryboardError) as ctx_turn:
            storyboard.validate_shots(dropped_turn_payload, p2_text, False, chars)
        self.assertEqual(ctx_turn.exception.detail.get('reason'), 'dropped_dialogue_turn')
        self.assertIn('没有', ctx_turn.exception.detail.get('droppedDialogue', ''))


class V7Stage6And7Tests(unittest.TestCase):
    def test_video_encoder_args_auto_and_override(self):
        old = os.environ.get('VIDEO_ENCODER')
        try:
            os.environ['VIDEO_ENCODER'] = 'libx264'
            args_cpu = media.video_encoder_args('final', threads=2)
            self.assertIn('libx264', args_cpu)
            self.assertIn('-threads', args_cpu)

            os.environ['VIDEO_ENCODER'] = 'nvenc'
            args_gpu = media.video_encoder_args('final')
            self.assertIn('h264_nvenc', args_gpu)
            self.assertIn('p5', args_gpu)
        finally:
            if old is None:
                os.environ.pop('VIDEO_ENCODER', None)
            else:
                os.environ['VIDEO_ENCODER'] = old

    def test_keyframe_cutout_compose_and_zimage_img2img_and_h3_guide(self):
        from PIL import Image, ImageDraw
        import json

        with tempfile.TemporaryDirectory() as tmp:
            tdir = Path(tmp)
            # Create synthetic plain gray studio portrait (832x1216) with dark silhouette in center
            portrait = Image.new('RGB', (400, 600), (195, 195, 195))
            dr = ImageDraw.Draw(portrait)
            dr.ellipse((120, 80, 280, 260), fill=(210, 165, 135))
            dr.rectangle((80, 260, 320, 600), fill=(30, 42, 65))
            p_path = tdir / 'portrait.png'
            portrait.save(p_path)

            scene = Image.new('RGB', (1344, 768), (22, 34, 52))
            s_path = tdir / 'scene.png'
            scene.save(s_path)

            cutout = keyframe.cutout_portrait(p_path)
            self.assertEqual(cutout.mode, 'RGBA')
            # Top-left corner of studio gray background must be transparent (alpha ~ 0)
            self.assertLess(cutout.getpixel((5, 5))[3], 15)
            # Center torso must remain opaque (alpha > 240)
            self.assertGreater(cutout.getpixel((200, 400))[3], 240)

            comp = keyframe.compose(s_path, cutout, placement={'x': 0.4, 'scale': 'medium', 'facing': 'left'})
            self.assertEqual(comp.size, (1344, 768))

            # Verify Z-Image img2img workflow structure
            i2i_wf = media.make_zimage_img2img_workflow('raw_kf.png', 'cinematic still', denoise=0.35, seed=7)
            self.assertEqual(i2i_wf['12']['class_type'], 'LoadImage')
            self.assertEqual(i2i_wf['13']['class_type'], 'VAEEncode')
            self.assertAlmostEqual(i2i_wf['3']['inputs']['denoise'], 0.35)

            # Verify MiniMaxH3AddGuide wiring when H3_FIRST_FRAME_GUIDE=1
            tpl = json.loads((BACKEND_DIR / 'sample' / 'workflow.json').read_text(encoding='utf-8'))
            roles = media.workflow_roles(tpl)
            old_g = os.environ.get('H3_FIRST_FRAME_GUIDE')
            try:
                os.environ['H3_FIRST_FRAME_GUIDE'] = '1'
                wf = media.make_workflow(
                    tpl, roles, {'prompt': 'test', 'name': 'shot01'},
                    'kf.png', 'run1', 1, mode='ref2v', duration=5.17,
                    uploaded_audio='voice.wav', extra_ref_images=['portrait.png'],
                    guide_first_frame='kf.png',
                )
                guide_nodes = [nid for nid, n in wf.items() if n.get('class_type') == 'MiniMaxH3AddGuide']
                self.assertEqual(len(guide_nodes), 1)
                gid = guide_nodes[0]
                self.assertEqual(wf[gid]['inputs']['frame_idx'], 0)
                # BasicGuider must now consume [gid, 0] instead of [h3_id, 0]
                guider = next(n for n in wf.values() if n.get('class_type') == 'BasicGuider')
                self.assertEqual(guider['inputs']['conditioning'], [gid, 0])
            finally:
                if old_g is None:
                    os.environ.pop('H3_FIRST_FRAME_GUIDE', None)
                else:
                    os.environ['H3_FIRST_FRAME_GUIDE'] = old_g

    def test_reporter_speaker_reconciliation(self):
        import storyboard
        chars = [
            {'id': 'lin_feng', 'name': '林枫'},
            {'id': 'taylor', 'name': '泰勒'},
            {'id': 'female_reporter', 'name': '金发女记者'},
            {'id': 'male_reporter', 'name': '挑衅男记者'},
            {'id': 'thin_reporter', 'name': '高瘦男记者'},
        ]
        # 1. Empty characterId on female reporter stammer binds female_reporter
        cid = storyboard._reconcile_speaker(
            '',
            '这……没有。',
            '“这……没有。”女记者的话语一下子卡了壳，一时之间竟然想不出来反驳的话语。',
            '中景，金发碧眼的女记者愣在原地，尴尬地低下头。',
            'dialogue',
            chars,
        )
        self.assertEqual(cid, 'female_reporter')
        # 2. Explicit female_reporter stays locked even when source has "女记者问道"
        cid2 = storyboard._reconcile_speaker(
            'female_reporter',
            '这并不能确保消灭三体舰队，先生。',
            '金发女记者站起身问道：“这并不能确保消灭三体舰队，先生。”',
            '女记者手握话筒发问。',
            'dialogue',
            chars,
        )
        self.assertEqual(cid2, 'female_reporter')
        # 3. Lin Feng addressing female reporter still binds lin_feng
        cid3 = storyboard._reconcile_speaker(
            'lin_feng',
            '女士，那么你有消灭三体舰队的计划？',
            '林枫笑道：“女士，那么你有消灭三体舰队的计划？”',
            '林枫看着台下的女记者微笑发问。',
            'dialogue',
            chars,
        )
        self.assertEqual(cid3, 'lin_feng')
        # 4. Inner thought mentioning female reporter does NOT bind female_reporter
        cid4 = storyboard._reconcile_speaker(
            '',
            '',
            '林枫看着眼前的女记者，心里毫无波澜。',
            '林枫微微挑眉看着台下的女记者。',
            'inner',
            chars,
        )
        self.assertEqual(cid4, 'lin_feng')
        # 5. Anonymous reporter when no reporter character exists stays empty (never binds lin_feng)
        minimal_chars = [{'id': 'lin_feng', 'name': '林枫'}, {'id': 'taylor', 'name': '泰勒'}]
        cid5 = storyboard._reconcile_speaker(
            '',
            '请问您对三体舰队有什么看法？',
            '一名记者站起身喊道：“请问您对三体舰队有什么看法？”',
            '台下记者举起话筒向台上的林枫发问。',
            'dialogue',
            minimal_chars,
        )
        self.assertEqual(cid5, '')
        # 6. Lin Feng speaking while looking down at a reporter ("俯瞰着那个台下的记者，说出了") keeps lin_feng
        cid6 = storyboard._reconcile_speaker(
            'lin_feng',
            '不好意思，有权真的就是了不起，就是可以为所欲为。',
            '林枫理所当然的点点头，俯瞰着那个台下的记者，说出了让在场所有人做梦都想不到的话。“不好意思，有权真的就是了不起，就是可以为所欲为。”',
            '林枫双手按在发布台上俯视台下记者。',
            'dialogue',
            chars,
        )
        self.assertEqual(cid6, 'lin_feng')

    def test_scene_list_not_truncated_by_broll_and_picture2_binding(self):
        import media
        import storyboard
        scenes = [f'broll_concept_{i:02d}' for i in range(35)] + ['hq_corridor', 'lin_feng_bedroom', 'press_conference_hall']
        ctx = {
            'chapter': '第5章',
            'passage': 2,
            'hasPreviousVideo': True,
            'current': '林枫看着台下的女记者问道：“女士，那么你有消灭三体舰队的计划？”\n“这……没有。”',
            'existingScenes': scenes,
            'previousApprovedShots': [{'index': 9, 'scene': '新闻发布厅', 'sceneId': 'press_conference_hall', 'characterId': 'female_reporter'}],
        }
        prompt_text = storyboard._format_user_prompt(ctx)
        self.assertIn('sceneId="press_conference_hall"', prompt_text)
        self.assertNotIn('broll_concept_00', prompt_text)

        # validate_shots snaps unrelated private room back to press_conference_hall during press continuity
        res = {
            'shots': [
                {
                    'source': '林枫看着台下的女记者问道：“女士，那么你有消灭三体舰队的计划？”',
                    'scene': '新闻发布厅',
                    'sceneId': 'lin_feng_bedroom',
                    'prompt': '林枫看着台下的女记者微笑发问，中近景镜头缓慢推轨。',
                    'voiceType': 'dialogue',
                    'dialogue': '女士，那么你有消灭三体舰队的计划？',
                    'narration': '',
                    'transition': 'cut',
                    'characterId': 'lin_feng',
                    'duration': 6,
                },
                {
                    'source': '“这……没有。”',
                    'scene': '新闻发布厅',
                    'sceneId': 'hq_corridor',
                    'prompt': '金发女记者愣在原地结巴回答，单人中近景。',
                    'voiceType': 'dialogue',
                    'dialogue': '这……没有。',
                    'narration': '',
                    'transition': 'cut',
                    'characterId': 'female_reporter',
                    'duration': 5,
                },
            ]
        }
        validated = storyboard.validate_shots(
            res, ctx['current'], True,
            characters=[{'id': 'lin_feng', 'name': '林枫'}, {'id': 'female_reporter', 'name': '金发女记者'}],
            previous_shots=ctx['previousApprovedShots'],
        )
        self.assertEqual(validated[0]['sceneId'], 'press_conference_hall')
        self.assertEqual(validated[1]['sceneId'], 'press_conference_hall')

        # media.compose_h3_prompt guarantees <Picture 2> in both subject_definitions & retention_analysis
        # AND injects missing <d>[Chinese] BEFORE overall_soundscape
        shot = {
            'dialogue': '没人比我更懂面壁！',
            'sceneId': 'press_conference_hall',
            'h3Prompt': (
                'subject_definitions:\n<Subject 1> is Lin Feng from <Picture 1>.\n'
                'retention_analysis:\n<Subject 1> keeps his appearance.\n'
                'detailed_description:\n[Shot 1] Lin Feng points at himself.\n'
                'overall_soundscape:\nsudden crowd gasps and camera shutters.\n'
                'non_diegetic_music: N/A'
            ),
        }
        compiled = media.compose_h3_prompt(
            shot, 'prompt', char_info={'name': '林枫', 'appearance': '黑发金丝眼镜'},
            wf_mode='ref2v', first_frame='lin_feng.jpg', has_ref_audio=True, has_scene_ref=True,
        )
        self.assertIn('<Picture 2>', compiled)
        self.assertIn('replace any plain studio background', compiled)
        self.assertLess(compiled.index('<d>[Chinese]'), compiled.index('overall_soundscape:'))

    def test_subtitle_pop_bounds_and_faster_whisper_babble_guard(self):
        import critic_qa
        import media
        import storyboard
        # Regression: 2-chunk subtitle with tiny trailing fragment (<=3 units) previously crashed IndexError on chunks[-2] += chunks.pop()
        cues = media.split_subtitle_cues('这并不能确保消灭三体舰队，先生。', 0.0, 4.0, style='Dialogue', max_units=13.0)
        self.assertGreaterEqual(len(cues), 1)
        # Same regression check in storyboard.split_long_dialogue
        parts = storyboard.split_long_dialogue('这并不能确保消灭三体舰队，先生。', max_chars=13)
        self.assertGreaterEqual(len(parts), 1)

        # Faster-Whisper babble guard: mild homophone passes, extra gibberish fails!
        ok1, _ = critic_qa._faster_whisper_passed('好的，泰勒先生。', '好的,太了先生。', 0.67, 0.333, 0.50, False)
        self.assertTrue(ok1)
        ok2, note2 = critic_qa._faster_whisper_passed(
            '我就在这送给各位一个明日新闻的标题',
            '我就在这儿送给各位一个明日新闻的标题,我就理小的助身。',
            0.94, 0.4706, 0.50, False,
        )
        self.assertFalse(ok2)
        self.assertIn('胡话', note2)
        ok3, _ = critic_qa._faster_whisper_passed(
            '将会成为击溃三体舰队的强大战略助力！',
            '每个谁心话得离离有了这只猪死。将会成为机会三体艰对的强大战略助力。',
            0.76, 1.0588, 0.50, False,
        )
        self.assertFalse(ok3)

    def test_v73_consistency_skills_integration(self):
        import consistency_skills
        import media
        import storyboard

        # 1. XiaoLuo 4-zone character turnaround board prompt
        board_p = consistency_skills.build_character_board_prompt('金发女记者', '三十岁西方女性，金发，深蓝西装', wears_glasses=False)
        self.assertIn('strict 90-degree side profile', board_p)
        self.assertIn('180-degree rear back view', board_p)
        self.assertNotIn('glasses', board_p.lower())

        # 2. Manju-Laoli continuity rules injected in storyboard system prompt & spatial ledger
        sys_p = storyboard.build_system_prompt()
        self.assertIn('180°', sys_p)
        self.assertIn('[reference generation + audio reference]', sys_p)
        ledger = consistency_skills.build_spatial_ledger_block(
            [{'characterId': 'lin_feng', 'scene': '发布会大厅', 'sceneId': 'press_conference_hall', 'placement': {'facing': 'left', 'scale': 'medium'}, 'action': '指向台下记者'}],
            lock_scene='发布会大厅', lock_scene_id='press_conference_hall',
        )
        self.assertIn('press_conference_hall', ledger)
        self.assertIn('180°', ledger)

        # 3. H3 Ref2VA protocol enhancement: task prefix + board de-grid + forced scene anchor + Picture 3 tail anchor
        shot = {
            'dialogue': '没人比我更懂面壁！',
            'voiceType': 'dialogue',
            'characterId': 'lin_feng',
            'sceneId': 'press_conference_hall',
            'h3Prompt': (
                'subject_definitions:\n<Subject 1> is Lin Feng from <Picture 1>.\n'
                'summary:\nLin Feng delivers a bold line.\n'
                'retention_analysis:\n<Subject 1> keeps his face.\n'
                'detailed_description:\n[Shot 1] Close-up of <Subject 1> raising one finger.\n'
                'overall_soundscape:\ncrowd gasps.\n'
                'non_diegetic_music: N/A'
            ),
        }
        compiled = media.compose_h3_prompt(
            shot, 'prompt', char_info={'name': '林枫', 'appearance': '黑发金丝眼镜'},
            wf_mode='ref2v', first_frame='lin_feng_board.png',
            has_ref_audio=True, has_scene_ref=True, is_char_board=True, has_prev_tail_ref=True,
        )
        self.assertIn('[reference generation + audio reference]', compiled)
        self.assertIn('NEVER render a split-screen', compiled)
        self.assertIn('[Environment Lock]', compiled)
        self.assertIn('press conference hall', compiled)
        self.assertIn('<Picture 3>', compiled)


if __name__ == '__main__':
    unittest.main()
