#!/usr/bin/env bash
# Ставит или обновляет бэкенд Автовольт 24. Запуск на сервере из папки server/:  sudo bash install.sh
# Повторный запуск безопасен: обновляет код и юниты, файл с переменными не трогает.
set -euo pipefail
cd "$(dirname "$0")"

python3 -c 'import sys; assert sys.version_info >= (3, 10), "нужен Python 3.10+"'
id avtovolt >/dev/null 2>&1 || useradd --system --no-create-home --shell /usr/sbin/nologin avtovolt

install -d -m 755 /opt/avtovolt
install -m 644 app.py /opt/avtovolt/app.py

install -d -m 700 /etc/avtovolt
if [ ! -f /etc/avtovolt/env ]; then
  install -m 600 /dev/null /etc/avtovolt/env
  cat > /etc/avtovolt/env <<'EOF'
# Яндекс-аккаунт сервиса. Пароли: id.yandex.ru -> Безопасность -> Пароли приложений (отдельный для Календаря и для Почты)
CALDAV_USER=
CALDAV_PASSWORD=
# Адрес календаря: заполнить первые две строки и выполнить
#   sudo bash -c 'set -a; . /etc/avtovolt/env; python3 /opt/avtovolt/app.py calendars'
CALDAV_URL=
SMTP_USER=
SMTP_PASSWORD=
# Куда слать заявки и утреннее письмо (можно несколько через запятую)
NOTIFY_TO=
# Короткая сводка «сервер жив» без данных клиентов; можно пусто или тот же SMTP_USER
HEALTH_TO=
# Адрес сайта, с которого принимаем заявки; домен .рф писать в punycode, без слэша в конце
# (punycode: python3 -c "print('автовольт24.рф'.encode('idna').decode())")
ALLOWED_ORIGINS=https://xn--24-6kcia8ctb7ae3i.xn--p1ai
RETENTION_DAYS=365
PORT=8787
EOF
  echo "Создан /etc/avtovolt/env: заполните его."
fi

HARDENING='User=avtovolt
Group=avtovolt
EnvironmentFile=/etc/avtovolt/env
StateDirectory=avtovolt
StateDirectoryMode=0700
UMask=0077
NoNewPrivileges=yes
ProtectSystem=strict
ProtectHome=yes
PrivateTmp=yes
PrivateDevices=yes
ProtectKernelTunables=yes
ProtectKernelModules=yes
ProtectKernelLogs=yes
ProtectControlGroups=yes
ProtectClock=yes
ProtectHostname=yes
ProtectProc=invisible
ProcSubset=pid
RestrictAddressFamilies=AF_INET AF_INET6 AF_UNIX
RestrictNamespaces=yes
RestrictRealtime=yes
RestrictSUIDSGID=yes
LockPersonality=yes
MemoryDenyWriteExecute=yes
CapabilityBoundingSet=
SystemCallArchitectures=native
SystemCallFilter=@system-service
SystemCallFilter=~@privileged @resources
MemoryMax=200M
TasksMax=64'

cat > /etc/systemd/system/avtovolt.service <<EOF
[Unit]
Description=Avtovolt 24 booking API
After=network-online.target
Wants=network-online.target
StartLimitIntervalSec=300
StartLimitBurst=10

[Service]
ExecStart=/usr/bin/python3 /opt/avtovolt/app.py serve
Restart=always
RestartSec=5
$HARDENING

[Install]
WantedBy=multi-user.target
EOF

cat > /etc/systemd/system/avtovolt-morning.service <<EOF
[Unit]
Description=Avtovolt 24 morning email and cleanup
After=network-online.target avtovolt.service
Wants=network-online.target

[Service]
Type=oneshot
ExecStart=/usr/bin/python3 /opt/avtovolt/app.py morning
$HARDENING
EOF

cat > /etc/systemd/system/avtovolt-morning.timer <<'EOF'
[Unit]
Description=Avtovolt 24 morning email at 10:00 Novokuznetsk

[Timer]
OnCalendar=*-*-* 10:00:00 Asia/Novokuznetsk
Persistent=true

[Install]
WantedBy=timers.target
EOF

systemctl daemon-reload
systemctl enable --now avtovolt-morning.timer
systemctl enable avtovolt.service
if grep -qE '^(CALDAV_URL|SMTP_PASSWORD|NOTIFY_TO|ALLOWED_ORIGINS=https://)=?$' /etc/avtovolt/env; then
  echo "Сервис включён в автозапуск, но не запущен: сначала заполните /etc/avtovolt/env, потом  systemctl restart avtovolt"
else
  systemctl restart avtovolt.service
  sleep 1
  curl -fsS http://127.0.0.1:"$(grep -oP '^PORT=\K\d+' /etc/avtovolt/env || echo 8787)"/api/health && echo "  <- API работает" || echo "API не ответил, смотрите: journalctl -u avtovolt -n 30"
fi
