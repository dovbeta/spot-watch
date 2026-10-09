#!/usr/bin/env bash
# Розгортання коміту на прод-сервер (там немає git: код їде архівом коміту). Зроблено за зразком plate-gate.
#
#   scripts/deploy.sh [--dry-run] [--init] [--allow-unpushed] [--force-unverified] [<commit>]   (за замовчуванням HEAD)
#
# Кроки (будь-яка помилка — зупинка; робоча версія не змінюється до кроку 6):
#   1. локально: коміт існує, запушений;
#   2. сервер: файли збігаються з комітом у .deployed_commit (ніхто не правив руками);
#   3. архів коміту -> ~/spot_watch.staging;
#   4. тестовий образ зі staging + pytest (unit і db) на окремій базі occupancy_test (НЕ occupancy);
#   5. pg_dump бази occupancy -> backups/occupancy_<час>_predeploy.dump;
#   6. staging -> робоча тека (видалені в коміті файли теж видаляються), build, up -d;
#   7. перевірки: /health, 401 без входу, міграції, воркер живий і модель завантажена, стан камер.
# --init — перше розгортання на чистий сервер: тека, .env з випадковими паролями (генерується НА сервері,
#          секрети не передаються), ваги моделі (scripts/fetch_model.py), запуск postgres. Далі — ті самі кроки.
# Відкат коду: scripts/deploy.sh <попередній коміт>. Міграції БД лише вперед — нові таблиці старому коду не заважають.
#
# Ціль — змінні DEPLOY_HOST (user@host), DEPLOY_KEY (ssh-ключ), DEPLOY_DIR; або файл .deploy.env (не в git).
set -euo pipefail
cd "$(dirname "$0")/.."
[ -f .deploy.env ] && . ./.deploy.env
: "${DEPLOY_HOST:?задайте DEPLOY_HOST (user@host) у .deploy.env}"
DEPLOY_KEY="${DEPLOY_KEY:-$HOME/.ssh/id_ed25519}"
DEPLOY_DIR="${DEPLOY_DIR:-spot_watch}"   # відносно домашньої теки на сервері

DRY=0 INIT=0 UNPUSHED=0 UNVERIFIED=0 REF=HEAD
for a in "$@"; do
  case "$a" in
    --dry-run) DRY=1 ;;
    --init) INIT=1 ;;
    --allow-unpushed) UNPUSHED=1 ;;
    --force-unverified) UNVERIFIED=1 ;;
    -h|--help) sed -n '2,20p' "$0"; exit 0 ;;
    -*) echo "невідомий параметр $a" >&2; exit 2 ;;
    *) REF="$a" ;;
  esac
done

say() { printf '\n\033[1m==> %s\033[0m\n' "$*"; }
die() { printf '\033[31mПОМИЛКА: %s\033[0m\n' "$*" >&2; exit 1; }
remote() { ssh -i "$DEPLOY_KEY" -o ConnectTimeout=10 -o BatchMode=yes "$DEPLOY_HOST" "$@"; }

# ---------- 1. локальні перевірки ----------
NEW=$(git rev-parse --verify "$REF^{commit}" 2>/dev/null) || die "коміт $REF не знайдено"
SHORT=$(git rev-parse --short "$NEW")
say "Коміт $SHORT: $(git log -1 --format=%s "$NEW")"
if [ "$UNPUSHED" = 0 ]; then
  git fetch -q origin || die "git fetch не вдався"
  [ -n "$(git branch -r --contains "$NEW" 2>/dev/null)" ] || die "коміт не запушено (--allow-unpushed, якщо свідомо)"
fi
[ -z "$(git status --porcelain --untracked-files=no)" ] || echo "увага: є незакомічені зміни — вони НЕ потраплять на сервер"

# ---------- 2. стан сервера ----------
say "Сервер $DEPLOY_HOST:~/$DEPLOY_DIR"
# Один деплой за раз: два паралельні ділять ~/$DEPLOY_DIR.staging і топчуть одне одного (2026-10-09: тести одного
# впали — «не знайдено тестів», а другий виклав на прод файли першого). mkdir атомарний — це і є блокування.
if [ "$DRY" = 0 ]; then
  LOCK="$DEPLOY_DIR.deploy.lock"
  if ! remote "mkdir ~/$LOCK" 2>/dev/null; then
    die "на сервері вже йде інший деплой ($(remote "cat ~/$LOCK/owner 2>/dev/null" | tr -d '\r')) — дочекайтесь; якщо він завис: ssh … rm -rf ~/$LOCK"
  fi
  printf '%s %s %s\n' "$(hostname)" "$(date -u +%Y-%m-%dT%H:%MZ)" "$SHORT" | remote "cat > ~/$LOCK/owner"
  trap 'remote "rm -rf ~/$LOCK" >/dev/null 2>&1' EXIT
fi
EXISTS=$(remote "[ -e ~/$DEPLOY_DIR ] && echo yes || echo no" | tr -d '\r\n ')
if [ "$INIT" = 1 ]; then
  [ "$EXISTS" = no ] || die "--init лише для чистого сервера, а ~/$DEPLOY_DIR уже існує"
  remote "command -v docker >/dev/null && docker compose version >/dev/null" || die "на сервері немає docker compose"
  echo "перше розгортання: теки ще немає, docker compose є"
  PREV="" DELETED=""
else
  [ "$EXISTS" = yes ] || die "на сервері немає ~/$DEPLOY_DIR — для першого розгортання запустіть з --init"
  PREV=$(remote "cat ~/$DEPLOY_DIR/.deployed_commit 2>/dev/null || true" | tr -d '\r\n ')
  if [ -n "$PREV" ] && git cat-file -e "$PREV^{commit}" 2>/dev/null; then
    PREV=$(git rev-parse "$PREV")
    echo "зараз розгорнуто: $(git log -1 --format='%h %s' "$PREV")"
    [ "$PREV" = "$NEW" ] && echo "цей коміт уже розгорнуто — буде повторне розгортання"
    # хеші файлів коміту без \r (на сервері бувають CRLF-копії з Windows)
    SUMS=$(git ls-tree -r --name-only "$PREV" | while IFS= read -r f; do
      printf '%s %s\n' "$(git show "$PREV:$f" | tr -d '\r' | sha1sum | cut -c1-40)" "$f"; done)
    DIFF=$(printf '%s\n' "$SUMS" | remote "cd ~/$DEPLOY_DIR && while read -r h f; do
        if [ ! -f \"\$f\" ]; then echo \"відсутній: \$f\";
        elif [ \"\$(tr -d '\r' < \"\$f\" | sha1sum | cut -c1-40)\" != \"\$h\" ]; then echo \"змінений: \$f\"; fi
      done")
    if [ -n "$DIFF" ]; then
      echo "$DIFF"
      [ "$UNVERIFIED" = 1 ] || die "файли на сервері відрізняються від $(git rev-parse --short "$PREV") — хтось правив руками? Розберіться або --force-unverified"
    else
      echo "файли на сервері збігаються з розгорнутим комітом"
    fi
    DELETED=$(git diff --name-only --diff-filter=D "$PREV" "$NEW")
    echo "змінено файлів: $(git diff --name-only "$PREV" "$NEW" | wc -l), видаляється: $(printf '%s' "$DELETED" | grep -c . || true)"
  else
    [ "$UNVERIFIED" = 1 ] || die "на сервері немає (відомого) .deployed_commit — звірте вручну, потім --force-unverified"
    PREV="" DELETED=""
  fi
fi
[ "$DRY" = 1 ] && { say "--dry-run: зупинка перед змінами"; exit 0; }

# ---------- 3. staging ----------
say "Завантаження коду в ~/$DEPLOY_DIR.staging"
git archive --format=tar "$NEW" | remote "rm -rf ~/$DEPLOY_DIR.staging && mkdir -p ~/$DEPLOY_DIR.staging && tar -x -C ~/$DEPLOY_DIR.staging"

# ---------- 4–7 на сервері ----------
# Серверна частина — з локальної копії скрипта (а не з коміту), тож відкат працює й на старі коміти.
DEL_B64=$(printf '%s' "$DELETED" | base64 | tr -d '\n')
remote "bash -s -- '$DEPLOY_DIR' '$NEW' '$DEL_B64' '$INIT'" < deploy/remote_deploy.sh \
  || die "розгортання зупинено (див. вище)"
# захист від «тихої» зупинки віддаленої частини: новий коміт має бути записаний на сервері
[ "$(remote "cat ~/$DEPLOY_DIR/.deployed_commit 2>/dev/null" | tr -d '\r')" = "$NEW" ] \
  || die "на сервері не записано $SHORT у .deployed_commit — розгортання не завершилось (див. вище)"
say "Готово: $SHORT розгорнуто.${PREV:+ Відкат коду: scripts/deploy.sh ${PREV:0:7}}"
[ "$INIT" = 1 ] && cat <<EOF

Далі (один раз):
  1. перший адміністратор — пароль вводите самі:
     ssh -t -i $DEPLOY_KEY $DEPLOY_HOST 'cd ~/$DEPLOY_DIR && docker compose exec api python -m occupancy.auth add-user admin --role admin'
  2. портал: http://${DEPLOY_HOST#*@}:8010 (порт — API_PORT у ~/$DEPLOY_DIR/.env) — додайте камери, розмітьте зони.
EOF
exit 0
