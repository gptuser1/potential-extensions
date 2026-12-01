#!/usr/bin/env python3
"""仓库自检：manifest/index 一致性、文件齐全、语法编译、接口文档一致性。

在仓库根目录运行：
    python3 tools/selftest.py

退出码非 0 即自检未通过，禁止发布。CI/发布前可直接挂载本脚本。
"""
import json
import re
import subprocess
import sys
from pathlib import Path

import py_compile

root = Path('.')
id_re = re.compile(r'^[a-z0-9][a-z0-9-]{0,62}$')

idx = json.loads((root / 'index.json').read_text(encoding='utf-8'))
seen = set()

for e in idx['extensions']:
    eid = e['id']
    path = e.get('path', eid)
    assert id_re.match(eid), f'bad id: {eid}'
    assert eid not in seen, f'duplicate id: {eid}'
    seen.add(eid)

    d = root / path
    assert d.is_dir(), f'missing dir: {d}'

    man = json.loads((d / 'manifest.json').read_text(encoding='utf-8'))
    assert man['id'] == eid, f'{eid}: manifest id mismatch'
    assert man['version'] == e['version'], f'{eid}: version mismatch'

    files = e.get('files') or []
    assert 'manifest.json' in files, f'{eid}: files must include manifest.json'
    for rel in files:
        assert (d / rel).is_file(), f'{eid}: missing file {rel}'

    for key in ('web', 'icon'):
        rel = (man.get(key) or '').lstrip('/')
        if rel:
            assert rel in files, f'{eid}: {key} not listed in files: {rel}'

    for py in d.rglob('*.py'):
        py_compile.compile(str(py), doraise=True)

print(f'OK: {len(idx["extensions"])} extensions')

# 接口文档一致性校验（有 service-api 围栏块时生效）
print('--- gen_service_docs.py --check ---')
res = subprocess.run(
    [sys.executable, 'tools/gen_service_docs.py', '--check'],
    cwd=root,
)
if res.returncode != 0:
    sys.stderr.write(
        '\n[selftest] 接口文档与 main.py 注释不一致。\n'
        '修复：改完 main.py 顶部 service-api 围栏后，跑一次\n'
        '    python3 tools/gen_service_docs.py\n'
        '重新生成 SERVICE.md / services.registry.json / doc/services.md，再提交。\n'
    )
    sys.exit(res.returncode)
