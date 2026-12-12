# Бэкенд записи Автовольт 24

Принимает заявки с сайта, проверяет занятость в Яндекс Календаре, создаёт событие и пишет письмо мастеру.
Каждое утро в 8:00 по Новокузнецку присылает сводку: выезды на сегодня и состояние сервера.
Только стандартная библиотека Python 3.10+, база SQLite в `/var/lib/avtovolt`.

## API

| Запрос | Ответ |
|---|---|
| `GET /api/slots?date=2027-01-20` | `{"busy": ["10:00", "14:00"]}`: только занятое время, без имён |
| `POST /api/booking` (JSON) | `200 {"ok": true, "confirmed": true}`, `409` время заняли, `429` лимит, `400 {"fields": [...]}` |
| `GET /api/health` | `{"ok": true}` |

Тело заявки: `name, phone, car, service, date, time, problem, consent (true), website (ловушка, пусто)`.

## Установка

```bash
# с Мака
scp -r server root@<сервер>:/root/avtovolt-src
# на сервере
sudo bash /root/avtovolt-src/install.sh          # ставит, включает автозапуск
sudo nano /etc/avtovolt/env                       # вписать CALDAV_USER и CALDAV_PASSWORD
sudo bash -c 'set -a; . /etc/avtovolt/env; python3 /opt/avtovolt/app.py calendars'   # узнать CALDAV_URL
sudo nano /etc/avtovolt/env                       # дописать остальное
sudo systemctl restart avtovolt && curl -s 127.0.0.1:8787/api/health
```

Обновление кода: скопировать папку заново и снова `sudo bash install.sh` (файл с переменными не перезаписывается).

## Caddy

Добавить в `/etc/caddy/Caddyfile` и `systemctl reload caddy`. Для домена `.рф` писать адрес в punycode.

```
api.<домен> {
	request_body {
		max_size 16KB
	}
	reverse_proxy 127.0.0.1:8787
}
```

## После перезагрузки

`avtovolt.service` (`Restart=always`) и `avtovolt-morning.timer` включены в автозапуск. Если сервер был выключен в 8:00,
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
