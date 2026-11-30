"""Cross-platform CJK font resolution for ASS subtitles and PIL title cards."""
import os
from pathlib import Path

_WINDOWS_BOLD_FONTS = (
    r'C:\Windows\Fonts\msyhbd.ttc',
    r'C:\Windows\Fonts\msyh.ttc',
    r'C:\Windows\Fonts\simhei.ttf',
)
_WINDOWS_REGULAR_FONTS = (
    r'C:\Windows\Fonts\msyh.ttc',
    r'C:\Windows\Fonts\msyhbd.ttc',
    r'C:\Windows\Fonts\simhei.ttf',
)
_LINUX_BOLD_PATTERNS = (
    '/usr/share/fonts/opentype/noto/NotoSansCJK-Bold.ttc',
    '/usr/share/fonts/opentype/noto/NotoSerifCJK-Bold.ttc',
    '/usr/share/fonts/opentype/noto/NotoSansCJK-Regular.ttc',
    '/usr/share/fonts/noto-cjk/NotoSansCJK-Bold.ttc',
    '/usr/share/fonts/truetype/wqy/wqy-zenhei.ttc',
    '/usr/share/fonts/truetype/wqy/wqy-microhei.ttc',
)
_LINUX_REGULAR_PATTERNS = (
    '/usr/share/fonts/opentype/noto/NotoSansCJK-Regular.ttc',
    '/usr/share/fonts/opentype/noto/NotoSerifCJK-Regular.ttc',
    '/usr/share/fonts/noto-cjk/NotoSansCJK-Regular.ttc',
    '/usr/share/fonts/truetype/wqy/wqy-microhei.ttc',
    '/usr/share/fonts/truetype/wqy/wqy-zenhei.ttc',
)


def _glob_linux_cjk_fonts():
    roots = (
        Path('/usr/share/fonts'),
        Path('/usr/local/share/fonts'),
        Path.home() / '.fonts',
        Path.home() / '.local' / 'share' / 'fonts',
    )
    keywords = ('notosanscjk', 'notoserifcjk', 'sourcehansans', 'wqy-microhei', 'wqy-zenhei')
    found = []
    for root in roots:
        if not root.is_dir():
            continue
        for ext in ('*.ttc', '*.ttf', '*.otf'):
            for path in root.rglob(ext):
                low = path.name.lower()
                if any(k in low for k in keywords):
                    found.append(str(path))
    return sorted(found)


def resolve_cjk_font(bold=False, required=True):
    """Locate a CJK TTF/TTC/OTF font file on Windows or Linux.

    Order: CJK_FONT_PATH env -> OS known paths -> Linux font directories glob.
    """
    env_path = (os.environ.get('CJK_FONT_PATH') or '').strip()
    if env_path:
        if Path(env_path).is_file():
            return env_path
        if required:
            raise RuntimeError(f'环境变量 CJK_FONT_PATH 指定的字体文件不存在：{env_path}')

    if os.name == 'nt':
        candidates = _WINDOWS_BOLD_FONTS if bold else _WINDOWS_REGULAR_FONTS
    else:
        candidates = _LINUX_BOLD_PATTERNS if bold else _LINUX_REGULAR_PATTERNS

    for cand in candidates:
        if Path(cand).is_file():
            return cand

    if os.name != 'nt':
        dynamic = _glob_linux_cjk_fonts()
        if dynamic:
            if bold:
                for p in dynamic:
                    if 'bold' in Path(p).name.lower() or 'black' in Path(p).name.lower():
                        return p
            return dynamic[0]

    if required:
        raise RuntimeError(
            '未找到可用中文字体（已检查 CJK_FONT_PATH 与系统字体目录）。'
            '请安装 fonts-noto-cjk 或设置环境变量 CJK_FONT_PATH。'
        )
    return None


def resolve_cjk_font_name():
    """Return font family name for ASS [V4+ Styles]."""
    explicit = (os.environ.get('CJK_FONT_NAME') or '').strip()
    if explicit:
        return explicit
    return 'Microsoft YaHei' if os.name == 'nt' else 'Noto Sans CJK SC'


def resolve_cjk_font_dir():
    """Return directory containing the resolved CJK font (for ffmpeg ass fontsdir)."""
    env_path = (os.environ.get('CJK_FONT_PATH') or '').strip()
    if env_path and Path(env_path).is_file():
        return str(Path(env_path).resolve().parent)
    if os.name == 'nt':
        return None
    font_path = resolve_cjk_font(bold=False, required=False)
    if font_path:
        return str(Path(font_path).resolve().parent)
    return None


def ass_filter(filename):
    """Build an FFmpeg ass=... video filter string with fontsdir when needed."""
    font_dir = resolve_cjk_font_dir()
    if not font_dir:
        return f'ass={filename}'
    escaped = font_dir.replace('\\', '/').replace(':', r'\:').replace("'", r"\'")
    return f"ass={filename}:fontsdir='{escaped}'"
