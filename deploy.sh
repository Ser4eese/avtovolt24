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

# Сайт: только публичные файлы, без server/, черновиков и README
rsync -az --delete --relative --chmod=D755,F644 --rsync-path="mkdir -p /var/www/avtovolt && rsync" \
  index.html privacy.html consent.html robots.txt sitemap.xml llms.txt og.png icons fonts brand/logo \
  "$HOST":/var/www/avtovolt/

# Бэкенд
rsync -az --delete --chmod=D700,F600 --rsync-path="mkdir -p /root/avtovolt-src && rsync" server/ "$HOST":/root/avtovolt-src/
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
