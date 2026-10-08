#!/usr/bin/env bash
# Серверна частина scripts/deploy.sh (запускається по ssh: bash -s -- <тека> <коміт> <base64 видалених файлів> <init 0|1>).
# Код коміту вже розпаковано в ~/<тека>.staging. Робоча тека не змінюється, доки не пройдуть тести.
set -euo pipefail
# Скрипт приходить через stdin (bash -s), тому все тіло — один блок: bash читає його повністю до виконання,
# і команда, що випадково читає stdin (docker compose exec), не «з'їсть» решту скрипта.
{
DIR="$HOME/$1" NEW="$2" DELETED=$(printf '%s' "${3:-}" | base64 -d) INIT="${4:-0}"
STAGING="$DIR.staging"
DB=occupancy TEST_DB=occupancy_test
IMAGE=spot-watch IMAGE_TEST=spot-watch:deploy-test
say() { printf '\n\033[1m==> %s\033[0m\n' "$*"; }
die() { printf '\033[31mПОМИЛКА: %s\033[0m\n' "$*" >&2; exit 1; }
[ -d "$STAGING" ] || die "немає $STAGING"

# ---------- 0. перше розгортання: тека, секрети, модель, база ----------
if [ "$INIT" = 1 ]; then
  [ ! -e "$DIR" ] || die "$DIR уже існує — --init лише для чистого сервера"
  say "Перше розгортання: $DIR"
  mkdir -p "$DIR"
  tar -C "$STAGING" -c . | tar -x -C "$DIR"   # робочої версії ще немає — захищати нічого
  cd "$DIR"
  mkdir -p data models backups
  # секрети генеруються тут і нікуди не передаються; SECRET_KEY — ключ Fernet (32 байти, urlsafe base64)
  umask 077
  cat > .env <<EOF
# Створено scripts/deploy.sh --init $(date -u +%Y-%m-%dT%H:%MZ). Не комітьте; втрата SECRET_KEY = адреси камер вводити заново.
POSTGRES_PASSWORD=$(head -c 24 /dev/urandom | base64 | tr -d '/+=' | head -c 32)
SECRET_KEY=$(head -c 32 /dev/urandom | base64 | tr '+/' '-_')
API_PORT=8010
# сервер спільний з ANPR — детекції авто не більше двох ядер
WORKER_CPUS=2
DETECTOR_THREADS=2
# портал за HTTPS (реверс-проксі)? тоді 1
# AUTH_COOKIE_SECURE=1
EOF
  umask 022
  echo ".env створено (паролі випадкові, див. $DIR/.env)"
  say "Тестовий образ"
  docker build -q -f "$STAGING/deploy/Dockerfile" -t "$IMAGE_TEST" "$STAGING" >/dev/null
  if [ ! -f models/yolox_s.onnx ]; then
    say "Ваги детектора (YOLOX-s, 35.9 МБ, перевірка SHA-256)"
    docker run --rm -v "$STAGING/scripts:/app/scripts:ro" -v "$DIR/models:/app/models" "$IMAGE_TEST" \
      python scripts/fetch_model.py </dev/null || die "не вдалося завантажити модель"
  fi
  say "Запуск postgres"
  docker compose up -d postgres </dev/null 2>&1 | tail -3
  for _ in $(seq 1 30); do
    docker compose exec -T postgres pg_isready -U "$DB" -d "$DB" </dev/null >/dev/null 2>&1 && break
    sleep 2
  done
fi

cd "$DIR"
[ -f .env ] && [ -f docker-compose.yml ] || die "$DIR не схожий на робочу теку (немає .env чи docker-compose.yml)"
PW=$(grep -E '^POSTGRES_PASSWORD=' .env | head -1 | cut -d= -f2- | sed -e 's/^["'\'']//' -e 's/["'\'']$//')
[ -n "$PW" ] || die "POSTGRES_PASSWORD не знайдено в .env"
docker compose ps --status running --services | grep -qx postgres || die "postgres не запущено"
psql_() { docker compose exec -T postgres psql -U "$DB" -v ON_ERROR_STOP=1 -At "$@"; }

# ---------- 4. тести на окремій базі ----------
if [ "$INIT" != 1 ]; then
  say "Тестовий образ зі staging"
  docker build -q -f "$STAGING/deploy/Dockerfile" -t "$IMAGE_TEST" "$STAGING" >/dev/null
fi
[ "$(psql_ -d postgres <<<"SELECT 1 FROM pg_database WHERE datname = '$TEST_DB'")" = 1 ] \
  || docker compose exec -T postgres createdb -U "$DB" "$TEST_DB" </dev/null
TEST_URL="postgresql://$DB:$PW@postgres:5432/$TEST_DB"
case "$TEST_URL" in */occupancy_test) ;; *) die "тестова база має бути occupancy_test" ;; esac
NET=$(docker inspect -f '{{range $k, $v := .NetworkSettings.Networks}}{{$k}} {{end}}' "$(docker compose ps -q postgres)" | awk '{print $1}')
say "Тести (pytest unit + db, база $TEST_DB, мережа $NET)"
rc=0
docker run --rm --network "$NET" -e TEST_DATABASE_URL="$TEST_URL" -e OCCUPANCY_CONFIG=configs/default.yaml \
  -v "$STAGING/tests:/app/tests:ro" -v "$STAGING/configs:/app/configs:ro" \
  "$IMAGE_TEST" sh -c 'pip install -q --disable-pip-version-check pytest httpx >/dev/null 2>&1
    python -m pytest -q -p no:cacheprovider tests > /tmp/out 2>&1; rc=$?; tail -15 /tmp/out; exit $rc' \
  > /tmp/spot_watch_deploy_tests.log 2>&1 || rc=$?
cat /tmp/spot_watch_deploy_tests.log
[ "$rc" = 0 ] && grep -qE '[0-9]+ passed' /tmp/spot_watch_deploy_tests.log || die "тести не пройшли (код $rc) — робочу версію не змінено"
if grep -qE '[0-9]+ skipped' /tmp/spot_watch_deploy_tests.log; then echo "увага: частину тестів пропущено (див. вище)"; fi

# ---------- 5. резервна копія ----------
say "Резервна копія бази $DB"
mkdir -p backups
BK="backups/${DB}_$(date -u +%Y-%m-%d_%H%M)_predeploy.dump"
docker compose exec -T postgres pg_dump -U "$DB" -Fc "$DB" </dev/null > "$BK.tmp" && mv "$BK.tmp" "$BK"
TABLES=$(docker compose exec -T postgres pg_restore -l < "$BK" | grep -c 'TABLE DATA' || true)
if [ "$INIT" = 1 ]; then
  echo "$BK (база ще порожня)"
else
  [ "$TABLES" -gt 0 ] || die "резервна копія порожня/бита: $BK"
  echo "$BK ($(du -h "$BK" | cut -f1), таблиць з даними: $TABLES)"
fi

# ---------- 6. перемикання ----------
say "Оновлення коду в $DIR"
if [ -n "$DELETED" ]; then
  while IFS= read -r f; do
    [ -n "$f" ] && [ -f "$f" ] && { rm -f -- "$f"; echo "видалено $f"; }
  done <<<"$DELETED"
fi
tar -C "$STAGING" -c . | tar -x -C "$DIR"
[ -f models/yolox_s.onnx ] || echo "УВАГА: немає models/yolox_s.onnx — детекції не буде (python scripts/fetch_model.py)"
say "Збірка й перезапуск"
docker compose build -q api </dev/null          # образ спільний для api і worker
docker compose up -d </dev/null 2>&1 | tail -15
echo "$NEW" > .deployed_commit

# ---------- 7. перевірки ----------
say "Перевірки"
api_get() {  # код відповіді API зсередини контейнера (без curl на хості)
  docker compose exec -T api python -c "import sys,urllib.request as u
try: print(u.urlopen('http://127.0.0.1:8000$1', timeout=5).status)
except u.HTTPError as e: print(e.code)
except Exception: print(0)" </dev/null 2>/dev/null | tr -d '\r'
}
ok=""
for _ in $(seq 1 30); do
  [ "$(api_get /health)" = 200 ] && { ok=1; break; }
  sleep 2
done
[ -n "$ok" ] || { docker compose logs --tail 30 api; die "API не відповідає на /health"; }
echo "/health: 200"
[ "$(api_get /api/cameras)" = 401 ] || die "/api/cameras без входу не повертає 401 — авторизація не працює!"
echo "/api/cameras без входу: 401"
psql_ -d "$DB" <<<"SELECT 'міграції: ' || string_agg(version, ', ' ORDER BY version) FROM schema_migrations"
sleep 20  # воркеру треба підключитися до камер і завантажити модель
W=$(psql_ -d "$DB" <<<"SELECT round(extract(epoch FROM now() - last_seen_at)) || ' с тому, детектор: '
  || COALESCE(info->>'detector', 'НЕМАЄ') FROM worker_status ORDER BY last_seen_at DESC LIMIT 1")
echo "воркер: ${W:-не відповідає}"
case "$W" in ''|*НЕМАЄ*) echo "УВАГА: воркер не працює або без моделі (docker compose logs worker)" ;; esac
psql_ -d "$DB" <<<"SELECT 'камери: ' || COALESCE(string_agg(status::text || ' ' || n, ', '), 'ще немає')
  FROM (SELECT status, count(*) n FROM camera GROUP BY status ORDER BY status) s"
docker compose ps --format '{{.Service}}: {{.State}} {{.Status}}'
rm -rf "$STAGING"
docker image rm -f "$IMAGE_TEST" >/dev/null 2>&1 || true
exit 0
}
