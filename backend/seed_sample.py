"""Import the existing opening episode into this standalone workspace."""
import argparse
import json
import shutil
from pathlib import Path

from media import ffmpeg, read_template

parser = argparse.ArgumentParser()
parser.add_argument('project', type=Path)
parser.add_argument('template', type=Path)
args = parser.parse_args()
sample = Path(__file__).parent / 'sample'
sample.mkdir(exist_ok=True)
for name in ('plan.json', 'captions.json'):
    shutil.copy2(args.project / name, sample / name)
for frame in args.project.glob('*_ref.png'):
    shutil.copy2(frame, sample / frame.name)
if (args.project / 'lin_feng_scene.png').exists():
    shutil.copy2(args.project / 'lin_feng_scene.png', sample / 'lin_feng_scene.png')
graph, _ = read_template(args.template)
(sample / 'workflow.json').write_text(json.dumps(graph, ensure_ascii=False, indent=2), encoding='utf-8')
count = len(json.loads((sample / 'plan.json').read_text(encoding='utf-8')))
for i in range(1, count + 1):
    name = f'shot_{i:03d}'
    raw = args.project / f'{name}.mp4'
    shutil.copy2(raw, sample / raw.name)
    ffmpeg('-y', '-ss', '1.2', '-i', str(raw), '-map', '0:v:0', '-vf', 'scale=560:-2',
           '-frames:v', '1', '-update', '1', str(sample / f'{name}.jpg'))
