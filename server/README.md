# Бэкенд записи Автовольт 24

Принимает заявки с сайта, проверяет занятость в Яндекс Календаре, создаёт событие и пишет письмо мастеру.
Каждое утро в 10:00 по Новокузнецку присылает сводку: записи на сегодня и состояние сервера.
Только стандартная библиотека Python 3.10+, база SQLite в `/var/lib/avtovolt`.

## API

| Запрос | Ответ |
|---|---|
| `GET /api/slots?date=2027-01-20` | `{"busy": ["10:00", "14:00"]}`: только занятое время, без имён |
| `POST /api/booking` (JSON) | `200 {"ok": true, "confirmed": true}`, `409` время заняли, `429` лимит, `400 {"fields": [...]}` |
| `GET /api/health` | `{"ok": true}` |

Тело заявки: `name, phone, car, service, date, time, problem, consent (true), website (ловушка, пусто)`.

## Установка и обновление

Всё ставится с Мака одной командой из корня репозитория (сайт, бэкенд, Caddy):

```bash
./deploy.sh root@<IP сервера> автовольт24.рф
```

Перед первым запуском:
1. A-записи `автовольт24.рф` и `www.автовольт24.рф` указывают на IP сервера (сначала DNS, потом deploy: иначе Let's Encrypt банит имя на час).
2. После первого deploy заполнить на сервере `/etc/avtovolt/env`:
   ```bash
   nano /etc/avtovolt/env    # CALDAV_USER, CALDAV_PASSWORD
   bash -c 'set -a; . /etc/avtovolt/env; python3 /opt/avtovolt/app.py calendars'   # покажет CALDAV_URL
   nano /etc/avtovolt/env    # остальное
   systemctl restart avtovolt && curl -s 127.0.0.1:8787/api/health
   ```

`deploy.sh` выкладывает сайт в `/var/www/avtovolt`, бэкенд в `/opt/avtovolt`, конфиг Caddy в `/etc/caddy/avtovolt.caddy`
(основной Caddyfile получает строку `import`; если проверка Caddy не прошла, всё возвращается как было).
Файл с переменными deploy не трогает.

## После перезагрузки

`avtovolt.service` (`Restart=always`) и `avtovolt-morning.timer` включены в автозапуск. Если сервер был выключен в 10:00,
утреннее письмо уйдёт сразу после включения (`Persistent=true`).

```bash
systemctl status avtovolt              # работает ли
journalctl -u avtovolt -n 50           # логи (без имён, телефонов и IP)
systemctl start avtovolt-morning       # прислать утреннее письмо сейчас
```

## Проверка кода

```bash
python3 server/test_app.py   # без сети: календарь и почта подменены
```
