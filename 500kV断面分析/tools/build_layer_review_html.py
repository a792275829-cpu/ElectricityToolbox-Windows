"""Generate a self-contained, offline review page from the local review data."""
from __future__ import annotations

import argparse
import base64
import hashlib
import json
import os
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
from tools.layer_review_server import DATA, IMAGE, WEB


def build(data_path: Path, image_path: Path, output_path: Path, *, force: bool = False) -> int:
    data = json.loads(data_path.read_text(encoding='utf-8'))
    if data.get('version') != 1 or not isinstance(data.get('nodes'), list) or not data['nodes']:
        raise ValueError('校对数据格式无效')
    key = hashlib.sha256(json.dumps([data.get('source'), [n['id'] for n in data['nodes']]], ensure_ascii=False).encode()).hexdigest()[:16]
    seed = json.dumps(data, ensure_ascii=False, separators=(',', ':')).replace('</', '<\\/').replace('\u2028', '\\u2028').replace('\u2029', '\\u2029')
    html = (WEB / 'index.html').read_text(encoding='utf-8')
    shared_css = (ROOT / 'tools/editor_theme.css').read_text(encoding='utf-8')
    dialog = (ROOT / 'tools/editor_dialog.js').read_text(encoding='utf-8')
    css = (WEB / 'styles.css').read_text(encoding='utf-8')
    app = (WEB / 'app.js').read_text(encoding='utf-8')
    offline = (WEB / 'offline.js').read_text(encoding='utf-8')
    image = base64.b64encode(image_path.read_bytes()).decode('ascii')
    scripts = (
        f'<script>window.reviewSeed={seed};window.reviewDatasetKey={json.dumps(key)};</script>'
        f'<script>{dialog}</script><script>{offline}</script><script>{app}</script>'
    )
    replacements = (
        ('样式链接', '<link rel="stylesheet" href="/editor_theme.css"><link rel="stylesheet" href="/styles.css">',
         f'<style>{shared_css}\n{css}</style>'),
        ('底图', 'src="/image.png"', f'src="data:image/png;base64,{image}"'),
        ('导入导出入口', '<button id="fit"',
         '<button id="export" type="button">导出结果</button>'
         '<label class="backup-import">导入结果<input id="import" type="file" '
         'accept=".json,application/json"></label><button id="fit"'),
        ('备份说明', '保存的记录是人工校对底稿，',
         '保存后记录存于本浏览器；请定期导出 JSON 备份，更换浏览器或电脑后可导入。'
         '记录不会自动同步至本机服务版。保存的记录是人工校对底稿，'),
        ('脚本链接', '<script src="/store.js"></script><script src="/editor_dialog.js"></script>'
         '<script src="/app.js"></script>', scripts),
    )
    for label, anchor, replacement in replacements:
        if html.count(anchor) != 1:
            raise ValueError(f'离线校对页模板有误：{label}应出现一次，未生成文件。')
        html = html.replace(anchor, replacement, 1)
    output_path.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.NamedTemporaryFile('w', encoding='utf-8', dir=output_path.parent, delete=False) as f:
        temp = Path(f.name)
        try:
            f.write(html)
        except OSError:
            f.close()
            temp.unlink(missing_ok=True)
            raise
    try:
        if force:
            os.replace(temp, output_path)
        else:
            # Windows rename refuses to replace a path created after the initial check.
            temp.rename(output_path)
    finally:
        temp.unlink(missing_ok=True)
    return len(data['nodes'])


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--data', type=Path, default=DATA)
    parser.add_argument('--output', type=Path, default=Path.home() / 'Downloads' / '500和220kV节点校对平台.html')
    parser.add_argument('--force', action='store_true', help='覆盖同名离线 HTML')
    args = parser.parse_args()
    try:
        if not args.force and args.output.exists():
            raise FileExistsError(args.output)
        count = build(args.data, IMAGE, args.output, force=args.force)
    except FileExistsError:
        parser.error(f'输出已存在，避免覆盖：{args.output}；请指定新的 --output 或显式使用 --force')
    print(f'已生成 {count} 条节点：{args.output}')


if __name__ == '__main__':
    main()
