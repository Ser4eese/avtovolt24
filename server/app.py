#!/usr/bin/env python3
"""Автовольт 24: заявки с сайта -> Яндекс Календарь (CalDAV) + письмо мастеру.

Команды:
  app.py serve      HTTP API на 127.0.0.1:$PORT (снаружи его закрывает Caddy)
  app.py morning    утреннее письмо: записи на сегодня + состояние сервера; чистка старых заявок
  app.py calendars  календари аккаунта с их CALDAV_URL (нужны только CALDAV_USER и CALDAV_PASSWORD)

Только стандартная библиотека, Python 3.10+.
"""
import base64
import hashlib
import hmac
import html
import ipaddress
import json
import os
import re
import secrets
import smtplib
import sqlite3
import sys
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
import uuid
import xml.etree.ElementTree as ET
from contextlib import closing
from datetime import date, datetime, timedelta, timezone
from email.message import EmailMessage
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from zoneinfo import ZoneInfo

TZ = ZoneInfo('Asia/Novokuznetsk')
HOURS = ['09:00', '10:00', '11:00', '12:00', '13:00', '14:00', '15:00', '16:00', '17:00', '18:00', '19:00']  # как на сайте
SLOT = timedelta(minutes=60)   # длительность одной записи
LEAD = timedelta(minutes=60)   # на сегодня: не раньше чем через час
MAX_DAYS = 13                  # запись на ближайшие 14 дней (сегодня + 13), как на сайте
SERVICES = {'Диагностика', 'Ремонт электрики', 'Генератор, стартер', 'Сигнализация', 'Прошивка, ключи', 'Другое'}
PER_DAY_LIMIT = 2              # заявок в сутки с одного IP или номера
MAX_BODY = 16 * 1024
CACHE_TTL = 60                 # секунд держим занятые слоты дня, чтобы не дёргать календарь
SMTP_HOST, SMTP_PORT = 'smtp.yandex.ru', 465
CALDAV_ROOT = 'https://caldav.yandex.ru/'
MONTHS = ['января', 'февраля', 'марта', 'апреля', 'мая', 'июня', 'июля', 'августа', 'сентября', 'октября', 'ноября', 'декабря']

REQUIRED = ['CALDAV_URL', 'CALDAV_USER', 'CALDAV_PASSWORD', 'SMTP_USER', 'SMTP_PASSWORD', 'NOTIFY_TO', 'ALLOWED_ORIGINS']
CFG = {}


def log(msg):
    print(msg, file=sys.stderr, flush=True)


def load_config(need=REQUIRED):
    missing = [k for k in need if not os.environ.get(k)]
    if missing:
        sys.exit('Не заданы переменные окружения: ' + ', '.join(missing))
    CFG.update({k: os.environ.get(k, '') for k in REQUIRED + ['HEALTH_TO']})
    CFG['ORIGINS'] = {o.strip().rstrip('/') for o in CFG['ALLOWED_ORIGINS'].split(',') if o.strip()}
    CFG['RETENTION_DAYS'] = int(os.environ.get('RETENTION_DAYS') or 365)
    CFG['DB_PATH'] = os.environ.get('DB_PATH') or '/var/lib/avtovolt/bookings.db'
    CFG['PORT'] = int(os.environ.get('PORT') or 8787)


# ---------- время ----------

def slot_start(d, hhmm):
    h, m = map(int, hhmm.split(':'))
    return datetime(d.year, d.month, d.day, h, m, tzinfo=TZ)


def day_bounds(d):
    start = datetime(d.year, d.month, d.day, tzinfo=TZ)
    return start, start + timedelta(days=1)


def fmt_day(d):
    return f'{d.day} {MONTHS[d.month - 1]}'


def utc_stamp(dt=None):
    return (dt or datetime.now(timezone.utc)).astimezone(timezone.utc).strftime('%Y-%m-%dT%H:%M:%S')


def ical_utc(dt):
    return dt.astimezone(timezone.utc).strftime('%Y%m%dT%H%M%SZ')


def parse_date(s):
    if not isinstance(s, str) or not re.fullmatch(r'\d{4}-\d{2}-\d{2}', s):
        return None
    try:
        return date.fromisoformat(s)
    except ValueError:
        return None


# ---------- CalDAV ----------

class CalendarError(Exception):
    pass


def dav(method, url, body=None, headers=None, depth=None):
    auth = base64.b64encode(f"{CFG['CALDAV_USER']}:{CFG['CALDAV_PASSWORD']}".encode()).decode()
    h = {'Authorization': 'Basic ' + auth, **(headers or {})}
    if depth is not None:
        h['Depth'] = str(depth)
    if isinstance(body, str):
        body = body.encode()
        h.setdefault('Content-Type', 'application/xml; charset=utf-8')
    req = urllib.request.Request(url, data=body, method=method, headers=h)
    try:
        with urllib.request.urlopen(req, timeout=10) as r:
            return r.read()
    except urllib.error.HTTPError as e:
        raise CalendarError(f'{method} -> HTTP {e.code}') from None
    except OSError as e:
        raise CalendarError(f'{method} -> {e}') from None


REPORT_XML = '''<?xml version="1.0" encoding="utf-8"?>
<C:calendar-query xmlns:D="DAV:" xmlns:C="urn:ietf:params:xml:ns:caldav">
 <D:prop><C:calendar-data><C:expand start="{s}" end="{e}"/></C:calendar-data></D:prop>
 <C:filter><C:comp-filter name="VCALENDAR"><C:comp-filter name="VEVENT">
  <C:time-range start="{s}" end="{e}"/>
 </C:comp-filter></C:comp-filter></C:filter>
</C:calendar-query>'''


def calendar_events(start, end):
    """События календаря, пересекающие [start, end): список (начало, конец, название)."""
    s, e = ical_utc(start), ical_utc(end)
    body = dav('REPORT', CFG['CALDAV_URL'], REPORT_XML.format(s=s, e=e), depth=1)
    events = []
    try:
        nodes = list(ET.fromstring(body).iter('{urn:ietf:params:xml:ns:caldav}calendar-data'))
    except ET.ParseError as e:
        raise CalendarError(f'ответ не XML: {e}') from None
    for node in nodes:
        events += parse_events(node.text or '')
    # ponytail: повторяющиеся события разворачивает сервер (<C:expand>); если он этого не сделает,
    # повтор займёт только свой первый день. Разбирать RRULE самим, если такое всплывёт.
    return [ev for ev in events if ev[0] < end and ev[1] > start]


def unescape(s):
    return re.sub(r'\\(.)', lambda m: '\n' if m.group(1) in 'nN' else m.group(1), s)


def parse_dt(params, value):
    if 'VALUE=DATE' in params.upper() and 'DATE-TIME' not in params.upper() or re.fullmatch(r'\d{8}', value):
        return datetime.strptime(value[:8], '%Y%m%d').replace(tzinfo=TZ), True
    if value.endswith('Z'):
        return datetime.strptime(value, '%Y%m%dT%H%M%SZ').replace(tzinfo=timezone.utc), False
    tz = TZ  # без часового пояса или с нестандартным TZID (Outlook) считаем местным временем
    m = re.search(r'TZID="?([^;:"]+)', params)
    if m:
        try:
            tz = ZoneInfo(m.group(1))
        except (KeyError, ValueError):
            pass
    return datetime.strptime(value[:15], '%Y%m%dT%H%M%S').replace(tzinfo=tz), False


def parse_duration(v):
    m = re.fullmatch(r'P(?:(\d+)W)?(?:(\d+)D)?(?:T(?:(\d+)H)?(?:(\d+)M)?(?:(\d+)S)?)?', v)
    if not m:
        return None
    w, d, h, mi, s = (int(x or 0) for x in m.groups())
    return timedelta(weeks=w, days=d, hours=h, minutes=mi, seconds=s)


def finish_event(p):
    if p.get('STATUS', ('', ''))[1].upper() == 'CANCELLED' or p.get('TRANSP', ('', ''))[1].upper() == 'TRANSPARENT':
        return None  # отменено или помечено «свободен»
    if 'DTSTART' not in p:
        return None
    start, all_day = parse_dt(*p['DTSTART'])
    dur = parse_duration(p['DURATION'][1]) if 'DURATION' in p else None
    if 'DTEND' in p:
        end = parse_dt(*p['DTEND'])[0]
    elif dur:
        end = start + dur
    else:
        end = start + (timedelta(days=1) if all_day else SLOT)
    return start, end, unescape(p.get('SUMMARY', ('', ''))[1])


def parse_events(ics):
    events, stack, cur = [], [], None
    for line in re.sub(r'\r?\n[ \t]', '', ics).replace('\r', '').split('\n'):
        name, _, value = line.partition(':')
        key, _, params = name.partition(';')
        key = key.upper()
        if key == 'BEGIN':
            stack.append(value.strip().upper())
            if stack[-1] == 'VEVENT':
                cur = {}
        elif key == 'END':
            if stack and stack[-1] == 'VEVENT' and cur is not None:
                try:
                    ev = finish_event(cur)
                except ValueError as e:
                    log(f'не разобрал событие: {e}')
                    ev = None
                if ev:
                    events.append(ev)
                cur = None
            if stack:
                stack.pop()
        elif cur is not None and stack and stack[-1] == 'VEVENT':  # VALARM и VTIMEZONE внутри не трогаем
            cur[key] = (params, value)
    return events


def busy_slots(d, events):
    return [t for t in HOURS if any(s < slot_start(d, t) + SLOT and e > slot_start(d, t) for s, e, _ in events)]


_cache, _cache_lock = {}, threading.Lock()


def get_busy(d, fresh=False):
    with _cache_lock:
        hit = _cache.get(d)
        if hit and not fresh and time.monotonic() - hit[0] < CACHE_TTL:
            return hit[1]
    busy = busy_slots(d, calendar_events(*day_bounds(d)))
    with _cache_lock:
        _cache[d] = (time.monotonic(), busy)
    return busy


def busy_days():
    """Занятые часы на все дни записи одним запросом к календарю (для сетки дней на сайте)."""
    today = datetime.now(TZ).date()
    days = [today + timedelta(days=i) for i in range(MAX_DAYS + 1)]
    events = calendar_events(day_bounds(days[0])[0], day_bounds(days[-1])[1])
    now = time.monotonic()
    busy = {d: busy_slots(d, events) for d in days}
    with _cache_lock:
        _cache.update({d: (now, b) for d, b in busy.items()})
    return {d.isoformat(): b for d, b in busy.items() if b}


_days_cache = [0.0, None]


def get_busy_days():
    with _cache_lock:
        if _days_cache[1] is not None and time.monotonic() - _days_cache[0] < CACHE_TTL:
            return _days_cache[1]
    res = busy_days()
    with _cache_lock:
        _days_cache[:] = [time.monotonic(), res]
    return res


def ical_escape(s):
    return s.replace('\\', '\\\\').replace(';', '\\;').replace(',', '\\,').replace('\r', '').replace('\n', '\\n')


def fold(line):
    out, cur = [], ''
    for ch in line:
        if len((cur + ch).encode()) > 75:
            out.append(cur)
            cur = ' ' + ch
        else:
            cur += ch
    out.append(cur)
    return '\r\n'.join(out)


def describe(b):
    parts = [f"Телефон: {b['phone']}", b['car'] and f"Авто: {b['car']}",
             b['problem'] and f"Что случилось: {b['problem']}", 'Заявка с сайта']
    return '\n'.join(p for p in parts if p)


def build_ics(uid, b, start):
    lines = ['BEGIN:VCALENDAR', 'VERSION:2.0', 'PRODID:-//Avtovolt24//booking//RU', 'BEGIN:VEVENT',
             f'UID:{uid}', f'DTSTAMP:{ical_utc(datetime.now(timezone.utc))}',
             f'DTSTART:{ical_utc(start)}', f'DTEND:{ical_utc(start + SLOT)}',
             'SUMMARY:' + ical_escape(f"{b['service']} — {b['name']}"),
             'DESCRIPTION:' + ical_escape(describe(b)),
             'END:VEVENT', 'END:VCALENDAR']
    return '\r\n'.join(fold(l) for l in lines) + '\r\n'


def calendar_create(uid, b, start):
    url = CFG['CALDAV_URL'].rstrip('/') + f'/{uid}.ics'
    dav('PUT', url, build_ics(uid, b, start).encode(),
        headers={'Content-Type': 'text/calendar; charset=utf-8', 'If-None-Match': '*'})


def calendar_delete(uid):
    """Удаляет событие, которое создал сам сервер (по uid заявки). События мастера не трогаем."""
    try:
        dav('DELETE', CFG['CALDAV_URL'].rstrip('/') + f'/{uid}.ics')
    except CalendarError as e:
        if 'HTTP 404' not in str(e):  # уже удалено вручную — тоже хорошо
            raise


def list_calendars():
    def propfind(url, prop, depth):
        return ET.fromstring(dav('PROPFIND', url, '<?xml version="1.0" encoding="utf-8"?><D:propfind xmlns:D="DAV:" '
                                 f'xmlns:C="urn:ietf:params:xml:ns:caldav"><D:prop>{prop}</D:prop></D:propfind>', depth=depth))

    def href(url, prop, tag):
        el = propfind(url, prop, 0).find(f'.//{tag}/{{DAV:}}href')
        if el is None or not el.text:
            sys.exit(f'Сервер не вернул {tag}')
        return urllib.parse.urljoin(url, el.text.strip())

    principal = href(CALDAV_ROOT, '<D:current-user-principal/>', '{DAV:}current-user-principal')
    home = href(principal, '<C:calendar-home-set/>', '{urn:ietf:params:xml:ns:caldav}calendar-home-set')
    for r in propfind(home, '<D:displayname/><D:resourcetype/>', 1).iter('{DAV:}response'):
        if r.find('.//{urn:ietf:params:xml:ns:caldav}calendar') is not None:
            name = r.findtext('.//{DAV:}displayname') or '(без названия)'
            print(f"{name}\n  CALDAV_URL={urllib.parse.urljoin(home, r.findtext('{DAV:}href').strip())}")


# ---------- почта ----------

MAIL_HTML = """<!doctype html><html><body style="margin:0;padding:0;background:#EDEFF2">
<table role="presentation" width="100%" cellpadding="0" cellspacing="0" style="background:#EDEFF2;padding:24px 12px;font-family:Arial,Helvetica,sans-serif;color:#14202E">
<tr><td align="center">
<table role="presentation" width="100%" cellpadding="0" cellspacing="0" style="max-width:560px;background:#FFFFFF;border-radius:12px">
<tr><td style="padding:18px 24px;border-bottom:1px solid #E3E6EA;font-size:17px;font-weight:800;letter-spacing:.03em">АВТО<span style="color:#1F4BFF">ВОЛЬТ 24</span></td></tr>
{warn}
<tr><td style="padding:24px 24px 4px"><div style="font-size:22px;font-weight:800;line-height:1.25">{title}</div>
<div style="font-size:16px;color:#4A5666;margin-top:6px">{subtitle}</div></td></tr>
<tr><td style="padding:12px 24px 8px">{body}</td></tr>
{button}
</table>
<div style="font-size:12px;color:#6B7684;padding:14px 0">Автовольт 24 · письмо отправлено сервером записи</div>
</td></tr></table></body></html>"""


def mail_html(title, subtitle='', rows=(), text='', warn='', button=None, extra=''):
    """Письмо в фирменном виде. rows — пары (подпись, значение); значение-кортеж (текст, ссылка) делает ссылку."""
    e = html.escape
    cells = []
    for label, val in rows:
        v = f'<a href="{e(val[1])}" style="color:#1F4BFF;text-decoration:none">{e(val[0])}</a>' if isinstance(val, tuple) else e(val)
        cells.append(f'<tr><td style="padding:8px 12px 8px 0;color:#6B7684;font-size:14px;vertical-align:top;width:120px">{e(label)}</td>'
                     f'<td style="padding:8px 0;font-size:16px;font-weight:600;border-bottom:1px solid #EDEFF2">{v}</td></tr>')
    body = (f'<table role="presentation" width="100%" cellpadding="0" cellspacing="0">{"".join(cells)}</table>' if cells else '')
    if text:
        body += f'<div style="font-size:15px;line-height:1.55;white-space:pre-wrap">{e(text)}</div>'
    body += extra  # уже собранный нами HTML (mail_section, mail_tiles)
    warn = (f'<tr><td style="padding:14px 24px;background:#FDECEC;color:#B3261E;font-weight:700;font-size:15px">{e(warn)}</td></tr>'
            if warn else '')
    button = (f'<tr><td style="padding:12px 24px 24px"><a href="{e(button[1])}" style="display:inline-block;background:#1F4BFF;color:#FFFFFF;'
              f'text-decoration:none;font-weight:700;font-size:16px;padding:14px 22px;border-radius:10px">{e(button[0])}</a></td></tr>'
              if button else '<tr><td style="padding:0 0 16px"></td></tr>')
    return MAIL_HTML.format(warn=warn, title=e(title), subtitle=e(subtitle), body=body, button=button)



def mail_section(title, rows, note=''):
    """Заголовок раздела и строки (подпись, значение); всё экранируется."""
    e = html.escape
    cells = ''.join(f'<tr><td style="padding:7px 12px 7px 0;font-size:15px;border-bottom:1px solid #EDEFF2">{e(str(a))}</td>'
                    f'<td style="padding:7px 0;font-size:15px;font-weight:700;text-align:right;border-bottom:1px solid #EDEFF2;'
                    f'white-space:nowrap">{e(str(b))}</td></tr>' for a, b in rows)
    note = f'<div style="font-size:12px;color:#6B7684;margin-top:6px">{e(note)}</div>' if note else ''
    return (f'<div style="margin-top:20px;font-size:13px;font-weight:700;letter-spacing:.06em;text-transform:uppercase;color:#6B7684">'
            f'{e(title)}</div><table role="presentation" width="100%" cellpadding="0" cellspacing="0">{cells}</table>{note}')


def mail_tiles(items):
    """Плитки с крупными цифрами: [(число, подпись), ...]."""
    e = html.escape
    tds = ''.join(f'<td style="padding:4px" width="{100 // len(items)}%"><div style="background:#F3F5F8;border-radius:10px;padding:12px">'
                  f'<div style="font-size:26px;font-weight:800;color:#1F4BFF">{e(str(n))}</div>'
                  f'<div style="font-size:13px;color:#4A5666">{e(label)}</div></div></td>' for n, label in items)
    return f'<table role="presentation" width="100%" cellpadding="0" cellspacing="0" style="margin:8px -4px 0"><tr>{tds}</tr></table>'


def send_mail(to, subject, text, html_body=None):
    msg = EmailMessage()
    msg['From'], msg['To'], msg['Subject'] = CFG['SMTP_USER'], to, subject
    msg.set_content(text)
    if html_body:
        msg.add_alternative(html_body, subtype='html')
    with smtplib.SMTP_SSL(SMTP_HOST, SMTP_PORT, timeout=20) as s:
        s.login(CFG['SMTP_USER'], CFG['SMTP_PASSWORD'])
        s.send_message(msg)


def notify_booking(b, d, t, in_cal):
    subject = f"Новая заявка: {fmt_day(d)}, {t} — {b['service']}"
    lines = [f'{fmt_day(d)}, {t}', f"Услуга: {b['service']}", f"Имя: {b['name']}", f"Телефон: {b['phone']}"]
    lines += [f"Авто: {b['car']}"] * bool(b['car']) + [f"Что случилось: {b['problem']}"] * bool(b['problem'])
    if not in_cal:
        subject = '⚠ ' + subject
        lines = ['Календарь не ответил: заявка НЕ добавлена в календарь. Перезвоните клиенту и внесите её вручную.', ''] + lines
    p = b['phone']
    rows = [('Имя', b['name']), ('Телефон', (f'+7 ({p[2:5]}) {p[5:8]}-{p[8:10]}-{p[10:12]}', f'tel:{p}'))]
    rows += [('Авто', b['car'])] * bool(b['car']) + [('Что случилось', b['problem'])] * bool(b['problem'])
    page = mail_html(b['service'], f'{fmt_day(d)}, {t}', rows,
                     warn='' if in_cal else 'Календарь не ответил: заявки НЕТ в календаре. Перезвоните клиенту и внесите её вручную.',
                     button=('Позвонить клиенту', f"tel:{b['phone']}"))
    try:
        send_mail(CFG['NOTIFY_TO'], subject, '\n'.join(lines), page)
    except (smtplib.SMTPException, OSError) as e:
        log(f'письмо о заявке не ушло: {e}')  # заявка уже в базе, утреннее письмо её покажет, если нет в календаре


# ---------- база ----------

def db():
    con = sqlite3.connect(CFG['DB_PATH'], timeout=10)
    con.execute('''CREATE TABLE IF NOT EXISTS bookings(
        id INTEGER PRIMARY KEY, created TEXT NOT NULL, date TEXT NOT NULL, time TEXT NOT NULL,
        name TEXT, phone TEXT, car TEXT, service TEXT, problem TEXT, ip TEXT, uid TEXT, in_calendar INTEGER NOT NULL)''')
    con.execute('CREATE TABLE IF NOT EXISTS meta(k TEXT PRIMARY KEY, v TEXT)')
    con.execute('CREATE TABLE IF NOT EXISTS events(day TEXT NOT NULL, name TEXT NOT NULL, visit TEXT NOT NULL, UNIQUE(day, name, visit))')
    return con


def ip_hash(con, ip):
    """IP храним только солёным хешем: для лимита заявок этого хватает."""
    with con:
        con.execute("INSERT OR IGNORE INTO meta VALUES('salt', ?)", (secrets.token_hex(16),))
    salt = con.execute("SELECT v FROM meta WHERE k = 'salt'").fetchone()[0]
    return hashlib.sha256((salt + ip).encode()).hexdigest()[:32]


# ---------- статистика ----------

# Что присылает сайт: один раз за просмотр страницы, без IP, без cookies и без содержимого полей
PAGE_EVENTS = {'view', 'view_bot', 'call', 'booking_seen', 'form_start', 'f_name', 'f_phone', 'f_day', 'f_time',
               'f_consent', 'submit', 'submit_invalid', 'sent', 'taken', 'send_error'}
BOT_UA = re.compile(r'bot|crawl|spider|slurp|headless|phantom|python|curl|wget|httpclient|java/|go-http|scrapy', re.I)
MAX_EVENTS_PER_DAY = 50_000  # чтобы флуд не раздул базу
EVENTS_KEEP_DAYS = 90


EVENTS_PER_IP = 300  # один живой посетитель даёт ~15 событий
_ev = {'day': None, 'total': 0, 'ip': {}}
_ev_lock = threading.Lock()


_vkey = {'day': None, 'key': b''}


def visitor(ip, ua):
    """Один человек за сутки = один посетитель. Ключ живёт только в памяти и меняется каждые сутки,
    так что хеш нельзя связать между днями и не восстановить IP. ponytail: после рестарта днём
    тот же человек посчитается ещё раз."""
    day = datetime.now(TZ).date()
    with _ev_lock:
        if _vkey['day'] != day:
            _vkey.update(day=day, key=secrets.token_bytes(32))
        key = _vkey['key']
    return hmac.new(key, f'{ip}|{ua}'.encode(), hashlib.sha256).hexdigest()[:16]


def event_allowed(ip):
    """Флуд с одного адреса не забивает дневной лимит. ponytail: счётчики в памяти, после рестарта с нуля."""
    day = datetime.now(TZ).date()
    with _ev_lock:
        if _ev['day'] != day:
            _ev.update(day=day, ip={})
        n = _ev['ip'].get(ip, 0)
        if n >= EVENTS_PER_IP:
            return False
        _ev['ip'][ip] = n + 1
        return True


def track(name, visit=None):
    day = datetime.now(TZ).date().isoformat()
    with closing(db()) as con, con:
        if con.execute('SELECT COUNT(*) FROM events WHERE day = ?', (day,)).fetchone()[0] < MAX_EVENTS_PER_DAY:
            con.execute('INSERT OR IGNORE INTO events VALUES(?, ?, ?)', (day, name, visit or uuid.uuid4().hex))


def funnel(stats, day):
    g = stats.get
    return [f'Сайт вчера, {fmt_day(day)}:',
            f'  Посетителей: {g("view", 0)}',
            f'  Нажали на номер телефона: {g("call", 0)}',
            f'  Долистали до записи: {g("booking_seen", 0)}',
            f'  Начали заполнять форму: {g("form_start", 0)}',
            f'    заполнили: имя {g("f_name", 0)} · телефон {g("f_phone", 0)} · день {g("f_day", 0)}'
            f' · время {g("f_time", 0)} · согласие {g("f_consent", 0)}',
            f'  Нажали «Отправить»: {g("submit", 0)} (не прошли проверку полей: {g("submit_invalid", 0)})',
            f'  Заявка ушла: {g("sent", 0)} (время уже заняли: {g("taken", 0)}, ошибка отправки: {g("send_error", 0)})',
            f'  Боты: {g("view_bot", 0)}, попались в ловушку формы {g("honeypot", 0)},'
            f' упёрлись в лимит заявок {g("limit", 0)}',
            '  (боты без JavaScript, например поисковые роботы, сюда не попадают)']


# ---------- заявка ----------

CTRL = re.compile(r'[\x00-\x08\x0b-\x1f\x7f\x85\u2028\u2029]')


def clean(v, maxlen, multiline=False):
    """'' если поля нет, None если оно неправильное."""
    if v is None:
        return ''
    if not isinstance(v, str):
        return None
    v = CTRL.sub('', v).strip()
    if not multiline:
        v = ' '.join(v.split())
    return v if len(v) <= maxlen else None


def validate(data, now=None):
    now = now or datetime.now(TZ)
    err, b = [], {}
    b['name'] = clean(data.get('name'), 60)
    if not b['name']:
        err.append('name')
    phone = data.get('phone') if isinstance(data.get('phone'), str) else ''
    digits = re.sub(r'\D', '', phone, flags=re.ASCII)
    if phone.strip().startswith('+'):
        digits = digits[1:] if digits.startswith('7') else ''  # только российские номера
    elif len(digits) == 11 and digits[0] in '78':
        digits = digits[1:]
    if len(digits) != 10 or digits[0] not in '3456789':
        err.append('phone')
    b['phone'] = '+7' + digits
    b['car'] = clean(data.get('car'), 60)
    b['problem'] = clean(data.get('problem'), 1000, multiline=True)
    err += [k for k in ('car',) if b[k] is None] + ['problem'] * (not b['problem'])  # «что случилось» обязательно
    b['service'] = data.get('service')
    if b['service'] not in SERVICES:
        err.append('service')
    d, t = parse_date(data.get('date')), data.get('time')
    if not d or not now.date() <= d <= now.date() + timedelta(days=MAX_DAYS):
        err.append('date')
    elif t not in HOURS or slot_start(d, t) < now + LEAD:
        err.append('time')
    if data.get('consent') is not True:
        err.append('consent')
    return b, err


BOOK_LOCK = threading.Lock()  # ponytail: одна блокировка на все заявки; при одном мастере этого с запасом


def book(data, ip):
    if data.get('website'):  # поле-ловушка: человек его не видит, бот заполняет
        track('honeypot')
        return 200, {'ok': True}
    b, err = validate(data)
    if err:
        return 400, {'error': 'invalid', 'fields': err}
    d, t = parse_date(data['date']), data['time']
    with BOOK_LOCK, closing(db()) as con:
        iph = ip_hash(con, ip)
        since = utc_stamp(datetime.now(timezone.utc) - timedelta(days=1))
        phh = ip_hash(con, b['phone'])  # тот же солёный хеш: телефон в базе после записи в календарь не храним
        n = con.execute('SELECT COUNT(*) FROM bookings WHERE created > ? AND (ip = ? OR phone IN (?, ?))',
                        (since, iph, b['phone'], phh)).fetchone()[0]
        if n >= PER_DAY_LIMIT:
            track('limit')
            return 429, {'error': 'limit'}
        uid = uuid.uuid4().hex
        try:
            if t in get_busy(d, fresh=True):
                return 409, {'error': 'taken'}
            calendar_create(uid, b, slot_start(d, t))
            in_cal = 1
        except CalendarError as e:
            log(f'календарь: {e}')
            in_cal = 0  # ponytail: календарь лежит -> занятость не проверить; принимаем, мастер подтвердит звонком
        # Заявка ушла в календарь -> личные данные в базе не храним, остаётся обезличенная строка для лимита.
        # Не ушла -> храним полностью, чтобы не потерять (утреннее письмо), до даты записи.
        pd = (None, phh, None, None) if in_cal else (b['name'], b['phone'], b['car'], b['problem'])
        with con:
            con.execute('INSERT INTO bookings(created, date, time, name, phone, car, service, problem, ip, uid, in_calendar) '
                        'VALUES(?,?,?,?,?,?,?,?,?,?,?)',
                        (utc_stamp(), d.isoformat(), t, pd[0], pd[1], pd[2], b['service'], pd[3], iph, uid, in_cal))
        with _cache_lock:
            _cache.pop(d, None)
    notify_booking(b, d, t, in_cal)
    return 200, {'ok': True, 'confirmed': bool(in_cal)}


# ---------- HTTP ----------

class Handler(BaseHTTPRequestHandler):
    server_version, sys_version = 'avtovolt', ''
    timeout = 15

    def allowed_origin(self):
        o = (self.headers.get('Origin') or '').rstrip('/')
        return o if o in CFG['ORIGINS'] else None

    def reply(self, code, obj, extra=()):
        body = b'' if code == 204 else json.dumps(obj, ensure_ascii=False).encode()
        self.send_response(code)
        headers = [('Content-Type', 'application/json; charset=utf-8'), ('Content-Length', str(len(body))),
                   ('Cache-Control', 'no-store'), ('X-Content-Type-Options', 'nosniff'), ('Vary', 'Origin'), *extra]
        if self.allowed_origin():
            headers.append(('Access-Control-Allow-Origin', self.allowed_origin()))
        for k, v in headers:
            self.send_header(k, v)
        self.end_headers()
        self.wfile.write(body)

    def foreign(self):
        """Запрос из браузера с чужого сайта."""
        return self.headers.get('Origin') is not None and not self.allowed_origin()

    def do_OPTIONS(self):
        if not self.allowed_origin():
            return self.reply(403, {'error': 'origin'})
        self.reply(204, {}, [('Access-Control-Allow-Methods', 'GET, POST'),
                                 ('Access-Control-Allow-Headers', 'Content-Type'), ('Access-Control-Max-Age', '600')])

    def do_GET(self):
        self.guarded(self.get)

    def do_POST(self):
        self.guarded(self.post)

    def guarded(self, fn):
        try:
            fn()
        except Exception as e:  # noqa: BLE001 — последний рубеж: логируем тип, клиенту общий ответ
            log(f'ошибка обработчика: {type(e).__name__}: {e}')
            try:
                self.reply(500, {'error': 'server'})
            except OSError:
                pass

    def get(self):
        u = urllib.parse.urlsplit(self.path)
        if u.path == '/api/health':
            return self.reply(200, {'ok': True})
        if u.path not in ('/api/slots', '/api/days'):
            return self.reply(404, {'error': 'not_found'})
        if self.foreign():
            return self.reply(403, {'error': 'origin'})
        if u.path == '/api/days':
            try:
                return self.reply(200, {'busy': get_busy_days()})
            except CalendarError as e:
                log(f'календарь: {e}')
                return self.reply(503, {'error': 'calendar'})
        d = parse_date(urllib.parse.parse_qs(u.query).get('date', [''])[0])
        today = datetime.now(TZ).date()
        if not d or not today <= d <= today + timedelta(days=MAX_DAYS):
            return self.reply(400, {'error': 'date'})
        try:
            self.reply(200, {'busy': get_busy(d)})
        except CalendarError as e:
            log(f'календарь: {e}')
            self.reply(503, {'error': 'calendar'})

    def post(self):
        path = urllib.parse.urlsplit(self.path).path
        if path not in ('/api/booking', '/api/event'):
            return self.reply(404, {'error': 'not_found'})
        if self.foreign():
            return self.reply(403, {'error': 'origin'})
        ctype = self.headers.get('Content-Type') or ''
        # sendBeacon шлёт строку как text/plain; заявки принимаем только JSON
        if not (ctype.startswith('application/json') or path == '/api/event' and ctype.startswith('text/plain')):
            return self.reply(415, {'error': 'content_type'})
        try:
            n = int(self.headers.get('Content-Length', ''))
        except ValueError:
            return self.reply(411, {'error': 'length'})
        if not 0 < n <= MAX_BODY:
            return self.reply(413, {'error': 'too_large'})
        try:
            data = json.loads(self.rfile.read(n))
        except ValueError:
            return self.reply(400, {'error': 'json'})
        if not isinstance(data, dict):
            return self.reply(400, {'error': 'json'})
        if path == '/api/event':
            name, visit = data.get('e'), data.get('v')
            if name not in PAGE_EVENTS or not isinstance(visit, str) or not re.fullmatch(r'[0-9a-f]{16}', visit):
                return self.reply(400, {'error': 'event'})
            if name == 'view' and BOT_UA.search(self.headers.get('User-Agent') or ''):
                name = 'view_bot'
            ip = self.client_ip()
            if event_allowed(ip):
                track(name, visitor(ip, self.headers.get('User-Agent') or ''))
            return self.reply(204, {})
        self.reply(*book(data, self.client_ip()))

    def client_ip(self):
        # Caddy перезаписывает X-Forwarded-For, клиент его не подделает (пока перед Caddy нет CDN)
        ip = (self.headers.get('X-Forwarded-For') or '').split(',')[-1].strip() or self.client_address[0]
        try:
            a = ipaddress.ip_address(ip)
        except ValueError:
            return ip
        return str(ipaddress.ip_network(f'{a}/64', strict=False)) if a.version == 6 else ip

    def log_request(self, code='-', size='-'):
        log(f'{self.command} {urllib.parse.urlsplit(self.path).path} {code}')  # без IP и параметров

    def log_message(self, fmt, *args):
        log(fmt % args)


# ---------- утреннее письмо ----------

def morning(stats_day=None):
    """Сводка: записи на сегодня + статистика сайта за stats_day (по умолчанию вчера, целые сутки)."""
    today = datetime.now(TZ).date()
    stats_day = stats_day or today - timedelta(days=1)
    problems = []
    try:
        with urllib.request.urlopen(f"http://127.0.0.1:{CFG['PORT']}/api/health", timeout=5):
            pass
    except OSError:
        problems.append('сайт не может отправлять заявки: API не отвечает')
    try:
        events = sorted(calendar_events(*day_bounds(today)))
    except CalendarError as e:
        events = None
        problems.append(f'календарь недоступен ({e})')
    # Заявки старше срока хранения: сначала их события в календаре (только наши, по uid), потом строки в базе
    cutoff = utc_stamp(datetime.now(timezone.utc) - timedelta(days=CFG['RETENTION_DAYS']))
    with closing(db()) as con:
        old = con.execute('SELECT id, uid, in_calendar FROM bookings WHERE created < ?', (cutoff,)).fetchall()
    gone = []
    for rid, uid, in_cal in old:
        try:
            if in_cal and uid:
                calendar_delete(uid)
            gone.append((rid,))
        except CalendarError as e:
            log(f'старое событие не удалилось, попробую завтра: {e}')
    if len(gone) < len(old):
        problems.append(f'не удалось удалить старых событий из календаря: {len(old) - len(gone)}')
    with closing(db()) as con, con:
        deleted = con.executemany('DELETE FROM bookings WHERE id = ?', gone).rowcount
        new = con.execute('SELECT COUNT(*) FROM bookings WHERE created >= ? AND created < ?',
                          tuple(map(utc_stamp, day_bounds(stats_day)))).fetchone()[0]
        lost = con.execute('SELECT date, time, service, name, phone FROM bookings WHERE in_calendar = 0 AND date >= ? '
                           'ORDER BY date, time', (today.isoformat(),)).fetchall()
        # личные данные: стираем у заявок, что уже в календаре (старые записи) или чья дата прошла
        con.execute('UPDATE bookings SET name = NULL, car = NULL, problem = NULL, phone = NULL '
                    'WHERE name IS NOT NULL AND (in_calendar = 1 OR date < ?)', (today.isoformat(),))
        # хеши телефона и IP нужны только для суточного лимита
        con.execute('UPDATE bookings SET ip = NULL, phone = NULL WHERE in_calendar = 1 AND created < ?',
                    (utc_stamp(datetime.now(timezone.utc) - timedelta(days=2)),))
        con.execute('DELETE FROM events WHERE day < ?', ((today - timedelta(days=EVENTS_KEEP_DAYS)).isoformat(),))
        yday = stats_day
        stats = dict(con.execute('SELECT name, COUNT(*) FROM events WHERE day = ? GROUP BY name', (yday.isoformat(),)))
    if lost:
        problems.append(f'заявок не в календаре: {len(lost)}')
    status = 'всё работает' if not problems else 'есть проблемы: ' + '; '.join(problems)

    lines = [f'Сегодня, {fmt_day(today)}:']
    if events is None:
        lines.append('  не удалось получить записи из календаря')
    elif not events:
        lines.append('  записей нет')
    for s, e, title in events or []:
        when = 'весь день' if e - s >= timedelta(days=1) else f'{s.astimezone(TZ):%H:%M}–{e.astimezone(TZ):%H:%M}'
        lines.append(f'  {when}  {title}')
    if lost:
        lines += ['', 'Эти заявки не попали в календарь (если уже внесли вручную, не обращайте внимания):']
        lines += [f'  {fmt_day(date.fromisoformat(d))}, {t} — {s}, {n}, {p}' for d, t, s, n, p in lost]
    lines += ['', f'Новых заявок с сайта {fmt_day(yday)}: {new}', '', *funnel(stats, yday), '', f'Сервер: {status}']
    count = 'нет данных' if events is None else len(events)
    title = f'Сегодня, {fmt_day(today)}: записей {count}'
    g = stats.get
    if events is None:
        day_rows = [('Календарь не ответил', '—')]
    else:
        day_rows = [('весь день' if e - s >= timedelta(days=1) else f'{s.astimezone(TZ):%H:%M}–{e.astimezone(TZ):%H:%M}', t)
                    for s, e, t in events] or [('Записей нет', '')]
    extra = mail_section('Записи на сегодня', day_rows)
    if lost:
        extra += mail_section('Не попали в календарь', [(f'{fmt_day(date.fromisoformat(d))}, {t}', f'{s_}, {n}, {p_}')
                                                        for d, t, s_, n, p_ in lost], 'Если уже внесли вручную, не обращайте внимания')
    extra += f'<div style="margin-top:20px;font-size:13px;font-weight:700;letter-spacing:.06em;text-transform:uppercase;color:#6B7684">Сайт за {fmt_day(yday)}</div>'
    extra += mail_tiles([(g('view', 0), 'посетителей'), (g('call', 0), 'нажали на номер'), (new, 'заявок')])
    extra += mail_section('Как шли к записи', [
        ('Долистали до записи', g('booking_seen', 0)), ('Начали заполнять форму', g('form_start', 0)),
        ('Заполнили имя / телефон', f"{g('f_name', 0)} / {g('f_phone', 0)}"),
        ('Выбрали день / время', f"{g('f_day', 0)} / {g('f_time', 0)}"), ('Отметили согласие', g('f_consent', 0)),
        ('Нажали «Отправить»', g('submit', 0)), ('Не прошли проверку полей', g('submit_invalid', 0)),
        ('Заявка ушла', g('sent', 0)), ('Время уже заняли', g('taken', 0)), ('Ошибка отправки', g('send_error', 0))])
    extra += mail_section('Боты', [('Ботов', g('view_bot', 0)), ('Попались в ловушку формы', g('honeypot', 0)),
                                   ('Упёрлись в лимит заявок', g('limit', 0))], 'Боты без JavaScript сюда не попадают')
    send_mail(CFG['NOTIFY_TO'], f"{'⚠ ' * bool(problems)}Автовольт 24, {fmt_day(today)}: записей {count}", '\n'.join(lines),
              mail_html(title, f'Сервер: {status}', warn='; '.join(problems), extra=extra))
    if CFG.get('HEALTH_TO'):  # короткая сводка без данных клиентов
        send_mail(CFG['HEALTH_TO'], f"{'⚠ ' if problems else ''}Автовольт 24: {status}",
                  f'Сервер: {status}\nЗаявок {fmt_day(yday)}: {new}\nПосетителей {fmt_day(yday)}: {g("view", 0)}'
                  f'\nУдалено старых заявок: {deleted}',
                  mail_html('Сервер записи', status, warn='; '.join(problems),
                            extra=mail_tiles([(new, f'заявок {fmt_day(yday)}'), (g('view', 0), f'посетителей {fmt_day(yday)}'), (deleted, 'удалено старых')])))


if __name__ == '__main__':
    cmd = sys.argv[1] if len(sys.argv) > 1 else ''
    if cmd == 'serve':
        load_config()
        db().close()
        srv = ThreadingHTTPServer(('127.0.0.1', CFG['PORT']), Handler)
        log(f"слушаю 127.0.0.1:{CFG['PORT']}")
        srv.serve_forever()
    elif cmd == 'morning':  # morning today — статистика за сегодня (для проверки)
        load_config()
        morning(datetime.now(TZ).date() if sys.argv[2:] == ['today'] else None)
    elif cmd == 'calendars':
        load_config(['CALDAV_USER', 'CALDAV_PASSWORD'])
        list_calendars()
    else:
        sys.exit(__doc__)
