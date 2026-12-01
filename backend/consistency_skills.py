"""v7.3 Consistency Skills Adapter (XiaoLuo Turnaround Board + Manju-Laoli Spatial Ledger + H3 Ref2VA Protocol).

Integrates three modular continuity rulesets into Story-Rework without altering idempotency keys
or breaking legacy single-portrait / dual-reference workflows:
1. XiaoLuo Visual Assets: 4-zone horizontal turnaround character board prompt (left 1/4 face closeup
   + right 3/4 front / strict 90-degree side / 180-degree back full-body views) + explicit physical
   scene landmark locking.
2. Manju-Laoli Continuity Ledger: cross-shot spatial ledger (fixed landmarks, 180-degree camera axis,
   left/right character blocking, visible action completion `actionAfter`, and 3.5-5 char/sec dialogue
   speech-budget guard).
3. Official MiniMax H3 Ref2VA Protocol: explicit `[reference generation]` / `[reference generation +
   audio reference]` task-type prefix in `summary:`, mandatory physical scene environment injection
   inside `detailed_description:` (preventing background fallback to generic rooms), multi-view board
   de-gridding guardrail, and optional `<Picture 3>` previous-tail lighting/axis continuity anchor.
"""
import os
import re

# Known fixed scene English architectural anchors injected into H3 detailed_description when LLM omits environment words.
SCENE_ENV_ANCHORS = {
    'press_conference_hall': (
        'inside the grand United Nations international press conference hall from <Picture 2>, '
        'dark wood podium with brushed metal microphones, deep blue paneled architectural wall backdrop, '
        'overhead stage spotlights, seated press audience and camera lenses in the hall'
    ),
    'press_audience_seats': (
        'inside the grand press conference auditorium seating area from <Picture 2>, '
        'tiered dark blue upholstered rows, warm overhead spotlights and cool blue ambient hall lighting'
    ),
    'hq_corridor': (
        'inside the modern Planetary Defense Council headquarters corridor from <Picture 2>, '
        'polished reflective floor, linear ceiling lights, glass and brass wall panels'
    ),
    'school_back_alley': (
        'outdoors in the narrow dark university back-gate brick night alley from <Picture 2>, '
        'damp asphalt ground, weathered brick walls, flickering dim warm yellow streetlight and deep night shadows'
    ),
}

MANJU_LAOLI_CONTINUITY_PROMPT = """
【v7.3 连续性与防跳景铁律（空间台账 + 180°轴线 + 动作终态 + 语速控制）】
1. **空间方位台账与 180° 轴线**：同一物理场景内必须固定光源方向、主要建筑/物件位置（如发布台在画面中后、记者席在台下、门窗方位固定），双人正反打严守 180° 轴线（甲朝右看则乙朝左看，严禁无过渡镜头突然越轴或人物瞬移）。
2. **每镜必写物理环境锚点**：每镜 `h3Prompt` 的 `detailed_description:` **必须显式写出当前 `sceneId` 对应的物理空间、灯光色温与标志背景物**（如发布厅深蓝背板与聚光灯/砖墙夜巷昏黄路灯），**严禁只写面部特写而漏写背景**，防止视频模型把背景脑补成无关客厅/房间！
3. **动作可见终态（`actionAfter`）**：单镜核心动作必须在分配时长内可见地完成终态（如举手指向→定格指向目标、拍桌→手掌稳落桌面、转身离去→完整迈步），严禁停在半截含糊状态；静听/凝视镜头可保持自然微动，不强行塞第二个杂乱动作。
4. **对白语速预算**：普通中文对白按 **3.5～5 字/秒** 估算，单镜可发音字符建议 `≤ (duration - 1) × 4.2`（留出约 0.8 秒起势与反应余韵），单句尽量控制在 24 字以内，杜绝念不完截断或末尾胡话。
5. **H3 官方任务前缀**：`h3Prompt` 的 `summary:` 必须以官方任务前缀开头——有音色参考的对白镜写 `[reference generation + audio reference]`，无音色参考/静音/B-roll 镜写 `[reference generation]`；若 `<Picture 1>` 为多视角角色整板，必须只渲染单个连续电影实景画面，严禁画成分格/四视图排版！
""".strip()


def skills_enabled():
    """Master switch for v7.3 consistency skills (enabled by default; set CONSISTENCY_SKILLS=0 to disable)."""
    return os.environ.get('CONSISTENCY_SKILLS', '1').strip().lower() not in ('0', 'false', 'off', 'no')


def character_board_enabled():
    return os.environ.get('CHARACTER_BOARD_MODE', '0').strip().lower() in ('1', 'true', 'on', 'yes')


def prev_tail_anchor_enabled():
    return os.environ.get('PREV_TAIL_ANCHOR', '0').strip().lower() in ('1', 'true', 'on', 'yes')


def build_character_board_prompt(name: str, appearance: str, style: str = 'live_action', wears_glasses: bool = False) -> str:
    """XiaoLuo 4-zone horizontal turnaround character board (1344x768) for cross-angle face & outfit locking.

    Layout: Left 1/4 front close-up portrait + Right 3/4 full-body front, strict 90-deg side profile,
    and 180-deg rear views at equal height on seamless neutral light-gray studio backdrop, zero text/borders.
    """
    eye_clause = (
        'thin gold-rimmed glasses framing clear eyes'
        if wears_glasses else
        'clear sharp uncovered natural eyes, bare face, strictly no eyewear'
    )
    if style == 'anime':
        style_block = (
            'High-budget 2D Japanese theatrical sci-fi anime character turnaround model sheet '
            '(MAPPA and Makoto Shinkai cinema style), crisp clean black ink linework, refined cel-shading, '
            'consistent 2D anime face proportions across all views'
        )
    else:
        style_block = (
            'Photorealistic cinematic film costume and character turnaround reference board, '
            'natural skin texture, realistic hair strands and fabric weave, soft even studio key light and weak fill light, '
            'true-to-life film photography (no plastic skin, no overexposure)'
        )
    return (
        f'{style_block}. Single unified horizontal reference sheet with four cleanly separated, non-overlapping zones '
        f'on a plain seamless neutral light gray background: '
        f'on the left quarter, a clear front-facing chest-up close-up portrait showing full head, hairstyle, and exact facial features; '
        f'on the right three-quarters arranged left-to-right at identical full-body height with feet aligned on the same baseline, '
        f'three full-body standing views of the exact same person — front view, strict 90-degree side profile view, '
        f'and 180-degree rear back view (back view shows only back of head and back of clothing, never turning around). '
        f'Subject: {name}, {appearance}, {eye_clause}. '
        f'Keep identical facial bone structure, exact age, hairstyle, body proportions, clothing layers, colors, and trim across all four views. '
        f'Natural relaxed standing posture with hands visible. '
        f'Strictly one person only, NO text, NO view labels, NO dividing lines, NO borders, NO watermarks, NO extra props or background scenery.'
    )


def build_spatial_ledger_block(previous_shots, lock_scene='', lock_scene_id=''):
    """Build a compact Manju-Laoli spatial ledger prompt block from the tail of previous approved shots."""
    if not previous_shots:
        return ''
    last = previous_shots[-1]
    prev_char = (last.get('characterId') or '').strip()
    prev_placement = last.get('placement') if isinstance(last.get('placement'), dict) else {}
    facing = (prev_placement.get('facing') or '').strip()
    scale = (prev_placement.get('scale') or '').strip()
    prev_action = (last.get('action') or '').strip()
    lines = ['【本场空间连续性台账（Manju-Laoli 空间锚定，严禁越轴或跳景）】']
    if lock_scene_id or lock_scene:
        lines.append(f'- 锁定物理场景：sceneId="{lock_scene_id}"（{lock_scene}）。未发生明确换场时，所有现实戏必须锁死该 sceneId 且在 h3Prompt 中显式写出该场景建筑与灯光。')
    if prev_char:
        axis_hint = f'，镜头末尾朝向 facing="{facing}"' if facing else ''
        scale_hint = f'，景别 scale="{scale}"' if scale else ''
        act_hint = f'，上镜终态动作：「{prev_action}」' if prev_action else ''
        lines.append(f'- 上镜末尾主体：characterId="{prev_char}"{axis_hint}{scale_hint}{act_hint}。本段第 1 镜正反打须延续 180° 视线轴线，不可与上镜景别雷同。')
    lines.append('- 语速预算：每镜对白严格控制 3.5~5 字/秒（单镜优先 12~24 字，留出反应余韵）。')
    return '\n'.join(lines)


def infer_scene_env_anchor(scene_id: str = '', scene_desc: str = '') -> str:
    """Return a concise English environment anchor for H3 detailed_description injection."""
    sid = str(scene_id or '').strip().lower()
    if sid in SCENE_ENV_ANCHORS:
        return SCENE_ENV_ANCHORS[sid]
    if sid.startswith(('broll_', 'concept_', 'vision_')):
        return ''
    if sid:
        readable = sid.replace('_', ' ')
        return (
            f'inside the exact {readable} physical environment from <Picture 2>, '
            f'strictly preserving the architecture, background landmarks, and ambient lighting of <Picture 2>'
        )
    return ''


def enhance_h3_ref2v_prompt(
    text: str,
    *,
    wf_mode: str = 'ref2v',
    has_char_ref: bool = False,
    is_char_board: bool = False,
    has_scene_ref: bool = False,
    scene_id: str = '',
    scene_desc: str = '',
    has_ref_audio: bool = False,
    has_prev_tail_ref: bool = False,
) -> str:
    """Apply H3 Ref2VA official protocol enhancements on top of compiled H3 prompts:
    1. Official `[reference generation + audio reference]` / `[reference generation]` task prefix in `summary:`.
    2. Multi-view turnaround board de-gridding lock when `<Picture 1>` is a 4-zone character sheet.
    3. Forced physical scene anchor inside `detailed_description:` when `<Picture 2>` is attached (prevents room drift).
    4. Optional `<Picture 3>` previous-tail lighting & spatial-axis continuity anchor.
    """
    if wf_mode != 'ref2v' or not text:
        return text

    out = text

    # 1. Official task-type prefix in summary:
    task_prefix = '[reference generation + audio reference]' if has_ref_audio else '[reference generation]'
    if 'summary:' in out and '[reference generation' not in out.lower():
        out = re.sub(r'(summary:\s*)', rf'\1{task_prefix} ', out, count=1)

    # 2. Character turnaround board de-gridding lock (XiaoLuo board -> single continuous cinema shot)
    if has_char_ref and is_char_board and 'turnaround reference sheet' not in out.lower():
        board_def = (
            '\n<Picture 1> is a multi-angle turnaround reference sheet (front portrait, side profile, and rear view) '
            'defining <Subject 1>\'s exact 3D facial structure, hairstyle, and wardrobe from every angle; '
            'render ONLY a single continuous full-frame live-action cinema scene of <Subject 1> — NEVER render a split-screen, '
            'collage, or multi-view grid layout.'
        )
        if 'retention_analysis:' in out:
            out = out.replace('retention_analysis:', f'retention_analysis:{board_def}', 1)
        elif 'subject_definitions:' in out:
            out = out.replace('subject_definitions:', f'subject_definitions:{board_def}', 1)

    # 3. Force-inject physical scene environment anchor inside detailed_description: (prevents LLM forgetting room/alley!)
    if has_scene_ref and 'detailed_description:' in out:
        anchor = infer_scene_env_anchor(scene_id, scene_desc)
        if anchor:
            dd_pos = out.find('detailed_description:')
            dd_tail = out[dd_pos:dd_pos + 450].lower()
            has_env_cue = any(
                k in dd_tail
                for k in ('<picture 2>', '<subject 2>', 'press conference', 'podium', 'corridor', 'alley', 'auditorium')
            )
            if not has_env_cue:
                out = out.replace(
                    'detailed_description:',
                    f'detailed_description:\n[Environment Lock] Set {anchor}. ',
                    1,
                )

    # 4. Optional <Picture 3> previous-tail lighting & spatial continuity anchor
    if has_prev_tail_ref and '<Picture 3>' not in out:
        p3_def = (
            '\n<Subject 3> is the lighting continuity, color temperature, and 180-degree camera-axis anchor from <Picture 3> '
            '(the tail frame of the immediately preceding shot in the same room).'
        )
        p3_ret = (
            '\n<Subject 3>: style_and_lighting_reference - match <Picture 3>\'s ambient exposure, color grade, and '
            'spatial continuity while keeping <Subject 1>\'s exact facial identity strictly locked to <Picture 1> and '
            'the room architecture locked to <Picture 2>.'
        )
        if 'subject_definitions:' in out:
            out = out.replace('subject_definitions:', f'subject_definitions:{p3_def}', 1)
        if 'retention_analysis:' in out:
            out = out.replace('retention_analysis:', f'retention_analysis:{p3_ret}', 1)

    return out
