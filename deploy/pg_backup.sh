#!/bin/sh
# Щоденний дамп PostgreSQL у /backups (том ./backups). Зберігаються останні BACKUP_KEEP_DAYS днів.
# Відновлення:  pg_restore -h <host> -U anpr -d anpr --clean --if-exists /backups/anpr_<дата>.dump
set -eu
KEEP="${BACKUP_KEEP_DAYS:-30}"
INTERVAL="${BACKUP_INTERVAL_S:-86400}"

until pg_isready -q; do echo "waiting for postgres..."; sleep 3; done

while true; do
  f="/backups/anpr_$(date +%Y-%m-%d_%H%M).dump"
  if pg_dump -Fc -f "$f.tmp"; then
    mv "$f.tmp" "$f"
    echo "$(date -Iseconds) backup ok: $f ($(du -h "$f" | cut -f1))"
  else
    rm -f "$f.tmp"
    echo "$(date -Iseconds) BACKUP FAILED" >&2
  fi
  find /backups -name 'anpr_*.dump' -mtime +"$KEEP" -delete
  sleep "$INTERVAL"
done
