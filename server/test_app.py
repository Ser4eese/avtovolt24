"""Проверка бэкенда без сети: python3 test_app.py (календарь и почта подменены)."""
import json
import os
import sys
import tempfile
import threading
import urllib.error
import urllib.request
from datetime import date, datetime, timedelta
from http.server import ThreadingHTTPServer

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import app  # noqa: E402

ORIGIN = 'https://avtovolt.example'

# --- разбор календаря ---
ICS = '\r\n'.join([
    'BEGIN:VCALENDAR',
    'BEGIN:VTIMEZONE', 'TZID:Asia/Novokuznetsk', 'BEGIN:STANDARD', 'DTSTART:19700101T000000', 'END:STANDARD', 'END:VTIMEZONE',
    'BEGIN:VEVENT', 'DTSTART;TZID=Asia/Novokuznetsk:20270120T100000', 'DTEND;TZID=Asia/Novokuznetsk:20270120T113000',
    'SUMMARY:Ремонт\\, срочно', ' BLAH', 'BEGIN:VALARM', 'TRIGGER:-PT15M', 'END:VALARM', 'END:VEVENT',
    'BEGIN:VEVENT', 'DTSTART:20270120T080000Z', 'DURATION:PT30M', 'SUMMARY:UTC', 'END:VEVENT',
    'BEGIN:VEVENT', 'DTSTART:20270120T120000Z', 'DTEND:20270120T130000Z', 'STATUS:CANCELLED', 'END:VEVENT',
    'BEGIN:VEVENT', 'DTSTART:20270120T110000Z', 'DTEND:20270120T120000Z', 'TRANSP:TRANSPARENT', 'END:VEVENT',
    'BEGIN:VEVENT', 'DTSTART;VALUE=DATE:20270121', 'SUMMARY:Выходной', 'END:VEVENT',
    'END:VCALENDAR', ''])
evs = app.parse_events(ICS)
assert len(evs) == 3, evs
assert evs[0][2] == 'Ремонт, срочноBLAH'
assert app.busy_slots(date(2027, 1, 20), evs) == ['10:00', '11:00', '15:00']  # 08:00Z = 15:00 по Новокузнецку
assert app.busy_slots(date(2027, 1, 21), evs) == app.HOURS
assert app.busy_slots(date(2027, 1, 22), evs) == []

# --- сборка события: экранирование, перенос строк, обратный разбор ---
b = {'name': 'Иван; «Петров», \\x', 'phone': '+79123456789', 'car': 'Lada Vesta 2019 ' * 3,
     'service': 'Генератор, стартер', 'problem': 'Не заводится\nутром, горит чек'}
ics = app.build_ics('u1', b, date(2027, 1, 20))
assert all(len(line.encode()) <= 75 for line in ics.split('\r\n'))
assert 'DTSTART;VALUE=DATE:20270120' in ics and 'DTEND;VALUE=DATE:20270121' in ics
assert app.parse_events(ics) == []  # «свободен»: заявка не закрывает день для других
(s, e, title), = app.parse_events(ics.replace('TRANSP:TRANSPARENT\r\n', ''))
assert (s, e) == app.day_bounds(date(2027, 1, 20)) and title == 'Перезвонить: Иван; «Петров», \\x'

# --- проверка заявки ---
now = datetime(2027, 1, 20, 12, 0, tzinfo=app.TZ)
ok = {'name': 'Иван', 'phone': '8 (912) 345-67-89', 'service': 'Диагностика', 'date': '2027-01-20',
      'problem': 'Не заводится', 'consent': True}
bk, err = app.validate(ok, now)
assert err == [] and bk['phone'] == '+79123456789', err
cases = {'phone': {'phone': '+7 912 345 67 8'}, 'date': {'date': '2027-01-19'},
         'consent': {'consent': 'true'}, 'name': {'name': '  '},
         }
for field, patch in cases.items():
    assert app.validate({**ok, **patch}, now)[1] == [field], field
assert app.validate({**ok, 'date': '2027-02-03'}, now)[1] == ['date']  # дальше двух недель
assert app.validate({**ok, 'date': '2027-02-02'}, now)[1] == []
assert app.validate({**ok, 'problem': ''}, now)[1] == []  # «что случилось» необязательно
assert app.validate(ok, now.replace(hour=19, minute=30))[1] == ['date']  # сегодня рабочий день уже кончился

# --- находки ревью безопасности ---
assert app.validate({**ok, 'phone': '+7 (012) 345-67-89'}, now)[1] == ['phone']  # код не с 0
assert app.validate({**ok, 'phone': '+7 ٩١٢ ٣٤٥ ٦٧ ٨٩'}, now)[1] == ['phone']  # не-ASCII цифры
bk2, _ = app.validate({**ok, 'name': 'x\u2028STATUS:CANCELLED\x85'}, now)
assert '\u2028' not in bk2['name'] and '\x85' not in bk2['name']
assert len(app.parse_events('BEGIN:VEVENT\nDTSTART:20270120T070000Z\nDTEND:20270120T080000Z\n'
                            'SUMMARY:a\u2028STATUS:CANCELLED\nEND:VEVENT')) == 1
_old_dav = app.dav
_old_cfg = dict(app.CFG); app.CFG.setdefault('CALDAV_URL', 'http://x/')
app.dav = lambda *a, **k: 'not xml'
try:
    app.calendar_events(now, now + timedelta(days=1)); raise AssertionError('ParseError не пойман')
except app.CalendarError:
    pass
app.dav = _old_dav; app.CFG.clear(); app.CFG.update(_old_cfg)
assert all(app.event_allowed('9.9.9.9') for _ in range(app.EVENTS_PER_IP)) and not app.event_allowed('9.9.9.9')

# --- HTTP целиком: календарь и почта подменены ---
CAL, MAIL, DOWN = [], [], []


def fake_events(start, end):
    if DOWN:
        raise app.CalendarError('down')
    return [(s, e, t) for s, e, t in CAL if s < end and e > start]


app.calendar_events = fake_events
CREATED = []
app.calendar_create = lambda uid, b, d: CREATED.append((d, b['name']))
HTML = []
app.send_mail = lambda to, subj, text, html_body=None: (MAIL.append((to, subj, text)), HTML.append(html_body))
tmp = tempfile.mkdtemp()
app.CFG.update(ORIGINS={ORIGIN}, DB_PATH=os.path.join(tmp, 'b.db'), NOTIFY_TO='master@x', HEALTH_TO='me@x', RETENTION_DAYS=365)
srv = ThreadingHTTPServer(('127.0.0.1', 0), app.Handler)
app.CFG['PORT'] = srv.server_port
threading.Thread(target=srv.serve_forever, daemon=True).start()
base = f'http://127.0.0.1:{srv.server_port}'


def call(method, path, body=None, origin=ORIGIN, ctype='application/json', ip='1.1.1.1'):
    h = {'X-Forwarded-For': ip}
    if origin:
        h['Origin'] = origin
    data = None
    if body is not None:
        data = json.dumps(body).encode()
        h['Content-Type'] = ctype
    req = urllib.request.Request(base + path, data=data, method=method, headers=h)
    try:
        with urllib.request.urlopen(req) as r:
            raw = r.read()
            return r.status, json.loads(raw) if raw else None, r.headers
    except urllib.error.HTTPError as e:
        return e.code, json.loads(e.read() or b'null'), e.headers


day = (datetime.now(app.TZ) + timedelta(days=2)).date().isoformat()
form = {'name': 'Иван', 'phone': '+7 (912) 345-67-89', 'car': '', 'service': 'Диагностика',
        'date': day, 'problem': 'Не заводится', 'consent': True}

code, body, h = call('GET', '/api/days')
assert (code, h['Access-Control-Allow-Origin']) == (200, ORIGIN) and body['busy'].get(day, []) == []
assert call('GET', f'/api/slots?date={day}')[0] == 404  # выбора времени больше нет
code, _, h = call('OPTIONS', '/api/booking')
assert code == 204 and 'POST' in h['Access-Control-Allow-Methods']
assert call('OPTIONS', '/api/booking', origin='https://evil.example')[0] == 403

assert call('POST', '/api/booking', form)[:2] == (200, {'ok': True, 'confirmed': True})
assert len(CREATED) == 1 and MAIL[-1][0] == 'master@x' and '+79123456789' in MAIL[-1][2]
assert 'href="tel:+79123456789"' in HTML[-1] and 'Позвонить клиенту' in HTML[-1]
assert 'время согласовать по телефону' in MAIL[-1][2]
CAL.append((*app.day_bounds(date.fromisoformat(day)), 'Выходной'))  # мастер закрыл день, пока клиент заполнял
assert call('POST', '/api/booking', {**form, 'phone': '9000000001'})[:2] == (409, {'error': 'taken'})
CAL.pop()

n_mail = len(MAIL)
assert call('POST', '/api/booking', {**form, 'website': 'spam'})[:2] == (200, {'ok': True})
assert len(CREATED) == 1 and len(MAIL) == n_mail  # ловушка: ничего не записано и не отправлено

code, body, _ = call('POST', '/api/booking', {**form, 'consent': False})
assert (code, body['fields']) == (400, ['consent'])
assert call('POST', '/api/booking', form, ctype='text/plain')[0] == 415
assert call('POST', '/api/booking', form, origin='https://evil.example')[0] == 403

assert call('POST', '/api/booking', {**form, 'phone': '9000000002'})[0] == 200  # 2-я с этого IP
assert call('POST', '/api/booking', {**form, 'phone': '9000000003'})[:2] == (429, {'error': 'limit'})
assert call('POST', '/api/booking', form, ip='2.2.2.2')[0] == 200  # 2-я с этого номера
assert call('POST', '/api/booking', form, ip='4.4.4.4')[0] == 429  # 3-я с номера, IP другой

DOWN.append(1)  # календарь лёг: заявку не теряем
code, body, _ = call('POST', '/api/booking', {**form, 'phone': '9000000004'}, ip='3.3.3.3')
assert (code, body) == (200, {'ok': True, 'confirmed': False})
assert MAIL[-1][1].startswith('⚠') and 'НЕ добавлена' in MAIL[-1][2]
assert 'заявки НЕТ в календаре' in HTML[-1]
app._days_cache[1] = None
assert call('GET', '/api/days')[0] == 503
DOWN.clear()

# --- личные данные: у заявок в календаре в базе нет имени и телефона, у потерянных — есть ---
with app.closing(app.db()) as con:
    rows = con.execute('SELECT name, phone, car, problem, in_calendar FROM bookings').fetchall()
assert any(r[4] == 1 for r in rows) and any(r[4] == 0 for r in rows), rows
for name, phone, car, problem, in_cal in rows:
    if in_cal:
        assert name is None and car is None and problem is None and not phone.startswith('+7'), rows
    else:
        assert name and phone.startswith('+7'), rows

# --- сетка дней: «выходной» на весь день попадает в занятые все часы ---
off = datetime.now(app.TZ).date() + timedelta(days=5)
CAL.append((app.day_bounds(off)[0], app.day_bounds(off)[1], 'Выходной'))
app._days_cache[1] = None
st, days = call('GET', '/api/days')[:2]
assert st == 200 and days['busy'][off.isoformat()] == app.HOURS, days
assert call('GET', '/api/days', origin='https://evil.example')[0] == 403
CAL.pop()

# --- статистика: событие считается один раз за просмотр, мусор отклоняется, боты помечаются ---
def beacon(body, ctype='text/plain;charset=UTF-8', ua='Mozilla/5.0'):
    req = urllib.request.Request(base + '/api/event', data=json.dumps(body).encode(), method='POST',
                                 headers={'Origin': ORIGIN, 'Content-Type': ctype, 'User-Agent': ua})
    try:
        with urllib.request.urlopen(req) as r:
            return r.status
    except urllib.error.HTTPError as e:
        return e.code


v1, v2 = 'a' * 16, 'b' * 16
assert beacon({'e': 'view', 'v': v1}) == 204
assert beacon({'e': 'view', 'v': v1}) == 204          # повтор с той же страницы не считается
assert beacon({'e': 'view', 'v': 'c' * 16}) == 204    # тот же человек открыл страницу снова: не считается
assert beacon({'e': 'view', 'v': v2}, ua='Googlebot/2.1') == 204
assert beacon({'e': 'f_phone', 'v': v1}, ctype='application/json') == 204
assert beacon({'e': 'drop_table', 'v': v1}) == 400    # только известные события
assert beacon({'e': 'view', 'v': 'не-hex'}) == 400
assert beacon({'e': 'honeypot', 'v': v1}) == 400      # служебные события снаружи не принимаются
today = datetime.now(app.TZ).date().isoformat()
with app.closing(app.db()) as con:
    got = dict(con.execute('SELECT name, COUNT(*) FROM events WHERE day = ? GROUP BY name', (today,)))
assert got['view'] == 1 and got['view_bot'] == 1 and got['f_phone'] == 1, got
assert got['honeypot'] == 1 and got['limit'] == 2, got  # из проверок заявок выше
# вчерашние события для утреннего письма
yday = (datetime.now(app.TZ).date() - timedelta(days=1)).isoformat()
with app.closing(app.db()) as con, con:
    con.executemany('INSERT INTO events VALUES(?, ?, ?)',
                    [(yday, 'view', f'{i:016x}') for i in range(7)] + [(yday, 'call', '1' * 16), (yday, 'sent', '2' * 16)])

# --- утреннее письмо: старые заявки удаляются, сводка для себя без данных клиентов ---
DELETED = []
app.calendar_delete = DELETED.append
with app.closing(app.db()) as con, con:
    con.execute("INSERT INTO bookings(created, date, time, uid, in_calendar) VALUES('2000-01-01T00:00:00', '2000-01-02', '10:00', 'old1', 1)")
    con.execute("INSERT INTO bookings(created, date, time, uid, in_calendar) VALUES('2000-01-01T00:00:00', '2000-01-02', '11:00', 'old2', 0)")
app.morning()
assert DELETED == ['old1'], DELETED
assert 'записей' in HTML[-2] and '<script' not in HTML[-2]  # из календаря удаляем только наши события, которые туда попали
(to1, subj1, text1), (to2, subj2, text2) = MAIL[-2:]
assert to1 == 'master@x' and 'не попали в календарь' in text1 and '9000000004' in text1 and subj1.startswith('⚠')
assert to2 == 'me@x' and 'Удалено старых заявок: 2' in text2 and '+7' not in text2
assert 'Посетителей: 7' in text1 and 'Нажали на номер телефона: 1' in text1 and 'Заявка ушла: 1' in text1
assert 'Посетителей ' in text2 and ': 7' in text2

def refuse(uid):
    raise app.CalendarError('DELETE -> HTTP 500')


app.calendar_delete = refuse
with app.closing(app.db()) as con, con:
    con.execute("INSERT INTO bookings(created, date, time, uid, in_calendar) VALUES('2000-01-01T00:00:00', '2000-01-02', '12:00', 'old3', 1)")
app.morning()
with app.closing(app.db()) as con:
    assert con.execute("SELECT COUNT(*) FROM bookings WHERE uid = 'old3'").fetchone()[0] == 1
assert 'не удалось удалить старых событий' in MAIL[-1][2]

srv.shutdown()
print('ok')
