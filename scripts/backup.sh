#!/usr/bin/env bash
# WhereToBotBG: ежедневный бэкап (БД + .env + config.yaml + сессия Telethon), шифрование age, выгрузка на Google Drive.
# Запускается cron'ом на хосте. Подробности и восстановление: docs/BACKUP.md
#   bash scripts/backup.sh           — сделать бэкап
#   bash scripts/backup.sh --check   — проверить, что свежий бэкап есть (иначе алерт админу)
set -Eeuo pipefail
export PATH="$PATH:/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin"

APP_DIR="${APP_DIR:-/opt/wheretobot}"
CONF="${WTB_BACKUP_CONF:-/etc/wtb-backup.conf}"
# shellcheck disable=SC1090
[ -f "$CONF" ] && . "$CONF"

BACKUP_DIR="${BACKUP_DIR:-/opt/backups}"
AGE_RECIPIENT="${AGE_RECIPIENT:-}"            # публичный ключ age (age1...), приватный хранит владелец
RCLONE_REMOTE="${RCLONE_REMOTE:-}"            # например gdrive:wheretobot-backups ; пусто = без выгрузки на Drive
TELEGRAM_UPLOAD="${TELEGRAM_UPLOAD:-1}"       # 1 = отправлять зашифрованный архив файлом админу в Telegram (лимит файла 50 МБ)
TELEGRAM_MAX_MB="${TELEGRAM_MAX_MB:-45}"
BACKUP_CHAT_ID="${BACKUP_CHAT_ID:-}"          # куда слать файлы бэкапа (личный чат, группа или канал, где бот админ); пусто = ADMIN_USER_ID. Алерты о сбоях всегда идут админу
SESSION_VOLUME="${SESSION_VOLUME:-wheretobot_session}"
KEEP_DAILY_DAYS="${KEEP_DAILY_DAYS:-14}"
KEEP_WEEKLY_DAYS="${KEEP_WEEKLY_DAYS:-56}"
KEEP_REMOTE_DAILY_DAYS="${KEEP_REMOTE_DAILY_DAYS:-30}"
KEEP_REMOTE_WEEKLY_DAYS="${KEEP_REMOTE_WEEKLY_DAYS:-365}"
STALE_HOURS="${STALE_HOURS:-36}"
NOTIFY_OK="${NOTIFY_OK:-0}"                   # 1 = сообщать об успехе после каждого запуска (по умолчанию: раз в неделю)

log() { echo "$(date '+%F %T') $*"; }

env_get() {   # значение переменной из .env (без кавычек и \r)
  grep -E "^$1=" "$APP_DIR/.env" 2>/dev/null | head -1 | cut -d= -f2- | tr -d '\r"' || true
}

notify() {    # сообщение админу через бота; токен не попадает в аргументы процесса
  local text="$1" token chat
  token="$(env_get TELEGRAM_BOT_TOKEN)"; chat="$(env_get ADMIN_USER_ID)"
  if [ -z "$token" ] || [ -z "$chat" ]; then log "notify: нет TELEGRAM_BOT_TOKEN/ADMIN_USER_ID в .env"; return 0; fi
  printf 'url = "https://api.telegram.org/bot%s/sendMessage"\n' "$token" \
    | curl -fsS --max-time 20 -K - --data-urlencode "chat_id=$chat" --data-urlencode "text=$text" -o /dev/null \
    || log "notify: отправка не удалась"
}

tg_send_file() {   # $1 = файл, $2 = подпись; токен не попадает в аргументы процесса
  local file="$1" caption="$2" token chat
  token="$(env_get TELEGRAM_BOT_TOKEN)"; chat="${BACKUP_CHAT_ID:-$(env_get ADMIN_USER_ID)}"
  [ -n "$token" ] && [ -n "$chat" ] || return 1
  printf 'url = "https://api.telegram.org/bot%s/sendDocument"\n' "$token" \
    | curl -fsS --max-time 120 -K - --form-string "chat_id=$chat" --form-string "caption=$caption" \
        --form-string "disable_notification=true" -F "document=@${file}" -o /dev/null
}

fail() { log "ОШИБКА: $*"; notify "❌ Бэкап WhereToBot не удался: $*"; exit 1; }

TEST_CT=""
WORK=""
cleanup() {
  if [ -n "$TEST_CT" ]; then docker rm -f "$TEST_CT" >/dev/null 2>&1 || true; fi
  if [ -n "$WORK" ]; then rm -rf "$WORK"; fi
}
on_error() { log "ОШИБКА (строка $1, код $2)"; notify "❌ Бэкап WhereToBot не удался (строка $1, код $2). Журнал: /var/log/wtb-backup.log"; }

# ---------- режим проверки свежести ----------
if [ "${1:-}" = "--check" ]; then
  newest="$(find "$BACKUP_DIR/daily" -name 'wtb-*.tar.age' -printf '%T@\n' 2>/dev/null | sort -n | tail -1 || true)"
  now="$(date +%s)"
  if [ -z "$newest" ] || [ $(( now - ${newest%.*} )) -gt $(( STALE_HOURS * 3600 )) ]; then
    log "свежего бэкапа нет (старше ${STALE_HOURS} ч или не найден)"
    notify "⚠️ WhereToBot: свежего бэкапа нет (последний старше ${STALE_HOURS} ч). Проверь /var/log/wtb-backup.log"
    exit 1
  fi
  log "проверка: свежий бэкап есть"
  exit 0
fi

# ---------- основной бэкап ----------
[ -n "$AGE_RECIPIENT" ] || { echo "AGE_RECIPIENT не задан (файл $CONF)" >&2; exit 2; }
mkdir -p "$BACKUP_DIR/daily" "$BACKUP_DIR/weekly"
chmod 700 "$BACKUP_DIR"
exec 9>"$BACKUP_DIR/.lock"
flock -n 9 || { log "бэкап уже выполняется, выхожу"; exit 0; }

WORK="$(mktemp -d "$BACKUP_DIR/.work.XXXXXX")"
trap cleanup EXIT
trap 'on_error $LINENO $?' ERR

cd "$APP_DIR"
t0="$(date +%s)"

log "1/6 pg_dump"
docker compose exec -T db sh -c 'pg_dump -U "$POSTGRES_USER" -d "$POSTGRES_DB" -Fc --no-owner' > "$WORK/db.dump"
size="$(stat -c %s "$WORK/db.dump")"
[ "$size" -gt 20000 ] || fail "дамп подозрительно мал ($size байт)"

log "2/6 проверка восстановления во временном контейнере"
sql_live()  { docker compose exec -T db sh -c 'psql -U "$POSTGRES_USER" -d "$POSTGRES_DB" -At'; }
sql_test()  { docker exec -i "$TEST_CT" psql -U postgres -d restore_test -At; }
TEST_CT="wtb-restore-test-$$"
docker run -d --rm --name "$TEST_CT" -e POSTGRES_PASSWORD=restore -e POSTGRES_DB=restore_test postgres:16-alpine >/dev/null
n=0
for _ in $(seq 1 60); do
  n="$(docker logs "$TEST_CT" 2>&1 | grep -c 'ready to accept connections' || true)"
  [ "$n" -ge 2 ] && break
  sleep 2
done
[ "$n" -ge 2 ] || fail "временная БД не запустилась за 2 минуты"
if ! docker exec -i "$TEST_CT" pg_restore -U postgres -d restore_test --no-owner --no-acl < "$WORK/db.dump" 2> "$WORK/restore.err"; then
  fail "pg_restore завершился с ошибкой: $(tail -3 "$WORK/restore.err" | tr '\n' ' ')"
fi
tables_live="$(echo "select count(*) from pg_tables where schemaname='public'" | sql_live)"
tables_test="$(echo "select count(*) from pg_tables where schemaname='public'" | sql_test)"
events_test="$(echo "select count(*) from events" | sql_test)"
[ "$tables_live" = "$tables_test" ] || fail "после восстановления таблиц $tables_test, а в рабочей БД $tables_live"
[ "$events_test" -gt 0 ] || fail "после восстановления таблица events пуста"
docker rm -f "$TEST_CT" >/dev/null 2>&1 || true
TEST_CT=""

log "3/6 файлы вне БД (.env, config.yaml, сессия Telethon)"
cp "$APP_DIR/.env" "$WORK/env"
cp "$APP_DIR/config.yaml" "$WORK/config.yaml"
docker run --rm -v "${SESSION_VOLUME}:/data:ro" --entrypoint tar postgres:16-alpine -C /data -cf - . > "$WORK/session.tar"
{
  echo "created=$(date -Is)"
  echo "git=$(git -C "$APP_DIR" rev-parse --short HEAD 2>/dev/null || echo unknown)"
  echo "tables=$tables_test events_in_restore_test=$events_test"
  (cd "$WORK" && sha256sum db.dump env config.yaml session.tar)
} > "$WORK/MANIFEST.txt"

log "4/6 шифрование (age)"
NAME="wtb-$(date +%F_%H%M).tar.age"
tar -C "$WORK" -cf - db.dump env config.yaml session.tar MANIFEST.txt | age -r "$AGE_RECIPIENT" -o "$WORK/$NAME"
[ -s "$WORK/$NAME" ] || fail "зашифрованный архив пуст"
chmod 600 "$WORK/$NAME"
mv "$WORK/$NAME" "$BACKUP_DIR/daily/$NAME"
FILE="$BACKUP_DIR/daily/$NAME"
IS_SUNDAY=0; [ "$(date +%u)" = 7 ] && IS_SUNDAY=1
if [ "$IS_SUNDAY" = 1 ]; then cp -p "$FILE" "$BACKUP_DIR/weekly/$NAME"; fi

log "5/6 очистка старых копий на сервере"
find "$BACKUP_DIR/daily"  -name 'wtb-*.tar.age' -mtime "+$KEEP_DAILY_DAYS"  -delete
find "$BACKUP_DIR/weekly" -name 'wtb-*.tar.age' -mtime "+$KEEP_WEEKLY_DAYS" -delete

log "6/6 выгрузка копий"
UPLOADS=()        # что удалось
UPLOAD_ERRORS=()  # что не удалось
if [ -n "$RCLONE_REMOTE" ]; then
  if rclone copyto "$FILE" "$RCLONE_REMOTE/daily/$NAME" --retries 3 \
     && { [ "$IS_SUNDAY" = 0 ] || rclone copyto "$FILE" "$RCLONE_REMOTE/weekly/$NAME" --retries 3; }; then
    rclone delete "$RCLONE_REMOTE/daily"  --min-age "${KEEP_REMOTE_DAILY_DAYS}d"  >/dev/null 2>&1 || true
    rclone delete "$RCLONE_REMOTE/weekly" --min-age "${KEEP_REMOTE_WEEKLY_DAYS}d" >/dev/null 2>&1 || true
    UPLOADS+=("Google Drive")
  else
    UPLOAD_ERRORS+=("Google Drive")
  fi
fi

secs=$(( $(date +%s) - t0 ))
bytes="$(stat -c %s "$FILE")"
kb=$(( bytes / 1024 ))
SUMMARY="${NAME} · ${kb} КБ · БД: ${tables_test} таблиц, events ${events_test} · проверка восстановления пройдена"

if [ "$TELEGRAM_UPLOAD" = 1 ]; then
  if [ "$bytes" -gt $(( TELEGRAM_MAX_MB * 1024 * 1024 )) ]; then
    log "архив больше ${TELEGRAM_MAX_MB} МБ, в Telegram не отправляю"
    UPLOAD_ERRORS+=("Telegram (файл больше ${TELEGRAM_MAX_MB} МБ)")
  elif tg_send_file "$FILE" "✅ WhereToBot бэкап: ${SUMMARY}"; then
    UPLOADS+=("Telegram")
  else
    UPLOAD_ERRORS+=("Telegram")
  fi
fi

if [ "${#UPLOADS[@]}" = 0 ] && [ -z "$RCLONE_REMOTE" ] && [ "$TELEGRAM_UPLOAD" != 1 ]; then
  UPLOAD_NOTE="копия только на сервере (выгрузка не настроена)"
else
  UPLOAD_NOTE="отправлено: ${UPLOADS[*]:-никуда}"
fi
log "готово: ${SUMMARY} · ${UPLOAD_NOTE} · ${secs} с"
if [ "${#UPLOAD_ERRORS[@]}" -gt 0 ]; then
  notify "⚠️ WhereToBot: бэкап создан на сервере, но НЕ отправлен: ${UPLOAD_ERRORS[*]}. ${SUMMARY}"
  exit 1
fi
# Когда архив ушёл в Telegram, подпись к файлу уже служит отчётом, отдельное сообщение не нужно.
# Если Telegram как способ отправки не используется, сообщаем об успехе по воскресеньям (или при NOTIFY_OK=1).
if [ "$TELEGRAM_UPLOAD" != 1 ] && { [ "$IS_SUNDAY" = 1 ] || [ "$NOTIFY_OK" = 1 ]; }; then
  notify "✅ WhereToBot: ${SUMMARY} · ${UPLOAD_NOTE} · ${secs} с"
fi
