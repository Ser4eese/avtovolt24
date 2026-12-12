#!/usr/bin/env python3
"""Собирает chipdale.html: та же страница, но мета для chip-dale.online
(заголовок вкладки, название и картинка в превью ссылки). Caddy отдаёт её на этом домене.
Запускается из deploy.sh; руками не править, править index.html."""
import re
from pathlib import Path

here = Path(__file__).parent
s = (here / 'index.html').read_text()
CD = 'https://chip-dale.online/'
SET = {
    r'<title>[^<]*</title>': '<title>Автосервис в Новокузнецке — Чип и Дейл × Автовольт 24</title>',
    r'<meta property="og:site_name" content="[^"]*">': '<meta property="og:site_name" content="Чип и Дейл × Автовольт 24">',
    r'<meta property="og:url" content="[^"]*">': f'<meta property="og:url" content="{CD}">',
    r'<meta property="og:image" content="[^"]*">': f'<meta property="og:image" content="{CD}og-cd.jpg?v=1">',
    r'<meta property="og:image:alt" content="[^"]*">': '<meta property="og:image:alt" content="Чип и Дейл × Автовольт 24: ремонт автомобилей в Новокузнецке">',
}
for pat, new in SET.items():
    s, n = re.subn(pat, lambda _: new, s, count=1)
    assert n == 1, f'не нашёл в index.html: {pat}'
(here / 'chipdale.html').write_text(s)
print('chipdale.html собран')
