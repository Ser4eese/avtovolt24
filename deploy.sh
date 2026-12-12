#!/usr/bin/env bash
# Выкладка сайта и бэкенда на сервер одной командой:
#   ./deploy.sh root@<IP сервера> автовольт24.рф
# Перед первым запуском: A-записи домена и www должны указывать на сервер (иначе Let's Encrypt
# забанит имя на час), а /etc/avtovolt/env заполняется на сервере руками (см. server/README.md).
set -euo pipefail
cd "$(dirname "$0")"

HOST=${1:?"использование: ./deploy.sh root@<IP> <домен>"}
DOMAIN=$(python3 -c 'import sys; print(sys.argv[1].encode("idna").decode())' "${2:?"нужен домен"}")

python3 server/test_app.py >/dev/null 2>&1 || { echo "Тесты бэкенда не прошли, не выкладываю"; exit 1; }

# macOS: без ._-файлов и расширенных атрибутов в архиве
export COPYFILE_DISABLE=1
TAR=(tar --no-xattrs --no-mac-metadata --exclude __pycache__ --exclude '.env*' -czf -)

python3 chipdale.py >/dev/null  # страница с метой для chip-dale.online

# Сайт: только публичные файлы, без server/, черновиков и README. Новая версия встаёт на место старой целиком.
"${TAR[@]}" index.html chipdale.html privacy.html consent.html robots.txt sitemap.xml llms.txt og.jpg og-cd.jpg icons fonts photos brand/logo |
  ssh "$HOST" 'set -e; mkdir -p /var/www; cd /var/www; rm -rf avtovolt.new avtovolt.old; mkdir avtovolt.new
    tar -xzf - --no-same-owner -C avtovolt.new; chmod -R u=rwX,go=rX avtovolt.new
    if [ -d avtovolt ]; then mv avtovolt avtovolt.old; fi; mv avtovolt.new avtovolt; rm -rf avtovolt.old'

# Бэкенд
"${TAR[@]}" -C server . |
  ssh "$HOST" 'set -e; rm -rf /root/avtovolt-src; mkdir -m 700 /root/avtovolt-src; tar -xzf - --no-same-owner -C /root/avtovolt-src'
sed "s/__DOMAIN__/$DOMAIN/g" server/avtovolt.caddy | ssh "$HOST" 'cat > /etc/caddy/avtovolt.caddy.new'

ssh "$HOST" bash -s <<'EOF'
set -euo pipefail
bash /root/avtovolt-src/install.sh
cd /etc/caddy
cp Caddyfile Caddyfile.bak-avtovolt
[ -f avtovolt.caddy ] && cp avtovolt.caddy avtovolt.caddy.old
mv avtovolt.caddy.new avtovolt.caddy
grep -qx 'import /etc/caddy/avtovolt.caddy' Caddyfile || printf '\nimport /etc/caddy/avtovolt.caddy\n' >> Caddyfile
if ! caddy validate --config Caddyfile --adapter caddyfile >/dev/null 2>&1; then
  cp Caddyfile.bak-avtovolt Caddyfile
  if [ -f avtovolt.caddy.old ]; then mv avtovolt.caddy.old avtovolt.caddy; else rm avtovolt.caddy; fi
  echo "Конфиг Caddy не прошёл проверку, вернул как было"; exit 1
fi
rm -f avtovolt.caddy.old
systemctl reload caddy
EOF

echo "Готово: https://$2"
