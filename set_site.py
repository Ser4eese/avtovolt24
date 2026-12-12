#!/usr/bin/env python3
"""Данные сайта, которые меняются, — в одном месте: site.json.

Поменять значение во всех файлах сайта сразу:
    python3 set_site.py ADDRESS "ул. Кузнецкое шоссе, 1а к5, бокс 5"
Проверить, что каждое значение из site.json есть на сайте:
    python3 set_site.py
"""
import json
import sys
from pathlib import Path

FILES = ['index.html', 'privacy.html', 'consent.html', 'llms.txt', 'robots.txt', 'sitemap.xml']
CFG = Path(__file__).with_name('site.json')

cfg = json.loads(CFG.read_text())
texts = {f: (Path(__file__).with_name(f)).read_text() for f in FILES}

if len(sys.argv) == 1:
    for key, val in cfg.items():
        n = sum(t.count(val) for t in texts.values())
        print(f'{key:9} {n:2} раз  {val}')
        if not n:
            sys.exit(f'{key}: значения нет ни в одном файле — site.json и сайт разошлись')
    sys.exit()

key, new = sys.argv[1], sys.argv[2]
if key not in cfg:
    sys.exit(f'нет такого ключа: {key}. Есть: {", ".join(cfg)}')
old = cfg[key]
for f, t in texts.items():
    if old in t:
        Path(__file__).with_name(f).write_text(t.replace(old, new))
        print(f'{f}: заменено {t.count(old)}')
cfg[key] = new
CFG.write_text(json.dumps(cfg, ensure_ascii=False, indent=2) + '\n')
