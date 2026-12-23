"""Ежедневная сводка «как дела» админу (#60): сбор, сервисы, ИИ, ошибки в логах, пользователи.

Раз в сутки по расписанию (config.yaml → daily_summary: mode, time по Белграду) и по кнопке «📋 Как дела» в админке.
Каждый раздел собирается отдельно: сбой одного не мешает остальным. Текст без разметки (parse_mode не нужен).
Источники: БД; logs/*_errors.log (метки времени в логах — UTC, как в контейнерах); logs/ai_usage.jsonl (пишет коллектор).
"""
from __future__ import annotations

import re
from collections import Counter
from datetime import datetime, timedelta, timezone
from pathlib import Path

from loguru import logger

from db.tables import Tables
from shared import ai_usage
from shared.config import config
from shared.tz import BELGRADE_TZ

MODES = ('off', 'on')
HOURS = 24
SERVICE_STALE_HOURS = 20          # коллекторы идут раз в 8 часов: тишина дольше — тревожный признак
RUNNING_STALE_MINUTES = 120       # «running» без сердцебиения дольше — завис или упал
MAX_LEN = 4000
_WEEKDAYS = ['Пн', 'Вт', 'Ср', 'Чт', 'Пт', 'Сб', 'Вс']
_MONTHS = ['января', 'февраля', 'марта', 'апреля', 'мая', 'июня', 'июля', 'августа', 'сентября', 'октября',
           'ноября', 'декабря']
_LOG_LINE = re.compile(r'^(\d{4}-\d\d-\d\d \d\d:\d\d:\d\d) \| (\w+)\s*\| [^|]*\| upd:[^|]*\| (.*)$')


def load_settings(raw: dict | None) -> dict:
    raw = raw or {}
    m = raw.get('mode', 'on')
    mode = ('on' if m else 'off') if isinstance(m, bool) else str(m).lower()   # YAML читает on/off как True/False
    if mode not in MODES:
        logger.warning(f"DAILY_SUMMARY_BAD_MODE | mode={mode!r} → on")
        mode = 'on'
    t = str(raw.get('time') or '09:00')
    try:
        h, m = map(int, t.split(':'))
        if not (0 <= h < 24 and 0 <= m < 60):
            raise ValueError
    except ValueError:
        logger.warning(f"DAILY_SUMMARY_BAD_TIME | time={t!r} → 09:00")
        h, m = 9, 0
    return {'mode': mode, 'hour': h, 'minute': m}


# ------------------------------------------------------------------ форматирование

def _k(n: int) -> str:
    n = int(n or 0)
    return f"{n / 1000:.1f}k" if n >= 10_000 else str(n)


def _ago(t: datetime | None, now: datetime) -> str:
    if t is None:
        return 'нет данных'
    mins = int((now - t).total_seconds() // 60)
    if mins < 90:
        return f"{max(mins, 0)} мин назад"
    return f"{mins // 60} ч назад" if mins < 48 * 60 else f"{mins // 1440} дн назад"


def _top(rows, limit: int = 4) -> str:
    return ', '.join(f"{n} {c}" for n, c in rows[:limit])


def _head(now: datetime) -> str:
    b = now.astimezone(BELGRADE_TZ)
    return f"📋 Как дела — {_WEEKDAYS[b.weekday()]}, {b.day} {_MONTHS[b.month - 1]}, {b:%H:%M} (Белград)"


# ------------------------------------------------------------------ разделы

async def _collection(pool, now: datetime) -> str:
    out = ["📥 Сбор за 24 ч"]
    for label, sql in (
        ("Посты каналов", f"""
            SELECT COALESCE('@' || c.username, c.title, m.channel_id::text) AS name,
                   count(*) FILTER (WHERE m.created_at >= $1) AS d1, count(*) AS w
            FROM {Tables.MESSAGES} m LEFT JOIN {Tables.CHANNELS} c ON c.channel_id = m.channel_id
            WHERE m.created_at >= $2 GROUP BY 1"""),
        ("События сайтов", f"""
            SELECT "source" AS name, count(*) FILTER (WHERE created_at >= $1) AS d1, count(*) AS w
            FROM {Tables.EVENTS} WHERE created_at >= $2 GROUP BY 1"""),
    ):
        rows = await pool.fetch(sql, now - timedelta(hours=HOURS), now - timedelta(days=7))
        day = sorted(((r['name'], r['d1']) for r in rows if r['d1']), key=lambda x: -x[1])
        silent = sorted(r['name'] for r in rows if not r['d1'])
        line = f"{label}: {sum(c for _, c in day)}"
        if day:
            line += f" (топ: {_top(day)})"
        out.append(line)
        if silent:
            out.append(f"  ⚠️ без новых за сутки (за неделю были): {', '.join(silent[:8])}"
                       + (f" и ещё {len(silent) - 8}" if len(silent) > 8 else ''))
    return '\n'.join(out)


async def _services(pool, now: datetime) -> str:
    rows = await pool.fetch(f"""
        SELECT DISTINCT ON (service) service, status, started_at, finished_at, heartbeat_at
        FROM {Tables.COLLECTOR_RUNS} ORDER BY service, started_at DESC""")
    out = ["⚙️ Сервисы (последний прогон)"]
    if not rows:
        out.append("записей о прогонах нет")
    for r in rows:
        when = r['finished_at'] or r['started_at']
        problem = None
        if r['status'] == 'error':
            problem = 'завершился ошибкой'
        elif r['status'] == 'running' and now - r['heartbeat_at'] > timedelta(minutes=RUNNING_STALE_MINUTES):
            problem = 'завис (нет сердцебиения)'
        elif now - r['started_at'] > timedelta(hours=SERVICE_STALE_HOURS):
            problem = f"давно не запускался (> {SERVICE_STALE_HOURS} ч)"
        mark = '⚠️' if problem else '✅'
        out.append(f"{mark} {r['service']}: {r['status']}, {_ago(when, now)}" + (f" — {problem}" if problem else ''))
    return '\n'.join(out)


async def _ai(pool, now: datetime, usage_path: Path | None = None) -> str:
    since = now - timedelta(hours=HOURS)
    recs = ai_usage.read_since(since, usage_path)
    s = ai_usage.summarize(recs)
    out = ["🤖 ИИ за 24 ч"]
    p = s.get('parsing')
    if p:
        total = p['resolved'] + p['fallback']
        share = f" ({p['fallback'] / total:.0%})" if total else ''
        out.append(f"Парсинг постов: прогонов {p['runs']}, оценено {p['resolved']}, запасная логика {p['fallback']}{share}, "
                   f"вызовов {p['calls']}, битых ответов {p['bad_outputs']}, токены {_k(p['tokens_in'])}/{_k(p['tokens_out'])}"
                   + (" ⚠️ ключ отвергнут" if p['auth_failed'] else '')
                   + (" ⚠️ модели исчерпаны" if p['exhausted'] else ''))
    else:
        out.append("Парсинг постов: прогонов с участием ИИ не было")
    d = s.get('digest_split')
    if d:
        out.append(f"Разрезание дайджестов: дайджестов {d['digests']}, строк {d['items']}, откатов {d['fallbacks']}, "
                   f"токены {_k(d['tokens_in'])}/{_k(d['tokens_out'])}")
    r = await pool.fetchrow(f"""
        SELECT count(*) AS runs, COALESCE(sum(requests), 0) AS req, COALESCE(sum(tokens_in), 0) AS tin,
               COALESCE(sum(tokens_out), 0) AS tout, COALESCE(sum(hidden), 0) AS hid,
               COALESCE(sum(unhidden), 0) AS unh, count(*) FILTER (WHERE status = 'error') AS err
        FROM {Tables.DEDUP_RUNS} WHERE started_at >= $1""", since)
    out.append(f"Дедуп: прогонов {r['runs']}, запросов {r['req']}, токены {_k(r['tin'])}/{_k(r['tout'])}, "
               f"скрыто {r['hid']}, возвращено {r['unh']}" + (f", ⚠️ ошибок {r['err']}" if r['err'] else ''))
    cl = await pool.fetchval(f"SELECT count(*) FROM {Tables.CARD_LINES} WHERE updated_at >= $1", since)
    out.append(f"Строки карточек: обновлено {cl}")
    al = ai_usage.alerts(recs)
    out.append("Алертов ИИ-парсинга: " + (str(len(al)) if al else 'нет'))
    for a in al[-3:]:
        out.append(f"  {str(a.get('text', ''))[:200]}")
    return '\n'.join(out)


def scan_error_logs(logs_dir: Path, since_utc: datetime) -> dict[str, dict]:
    """По файлам *_errors.log: {сервис: {'errors': n, 'warnings': n, 'top': Counter}} за период.
    Продолжения (трейсбеки) не считаются: строка с меткой времени = одна запись."""
    since = since_utc.replace(tzinfo=None)
    res: dict[str, dict] = {}
    for f in sorted(Path(logs_dir).glob('*_errors.log')):
        try:
            if datetime.fromtimestamp(f.stat().st_mtime, timezone.utc).replace(tzinfo=None) < since:
                continue
            st = {'errors': 0, 'warnings': 0, 'top': Counter()}
            with f.open(encoding='utf-8', errors='replace') as fh:
                for line in fh:
                    m = _LOG_LINE.match(line.rstrip('\n'))
                    if not m:
                        continue
                    try:
                        ts = datetime.strptime(m.group(1), '%Y-%m-%d %H:%M:%S')
                    except ValueError:
                        continue
                    if ts < since:
                        continue
                    level, msg = m.group(2).upper(), m.group(3)
                    if level == 'WARNING':
                        st['warnings'] += 1
                    elif level in ('ERROR', 'CRITICAL'):
                        st['errors'] += 1
                    else:
                        continue
                    key = re.sub(r'\d+', '#', msg.split(' | ')[0].strip())[:60]
                    st['top'][key] += 1
            if st['errors'] or st['warnings']:
                res[f.name[:-len('_errors.log')]] = st
        except OSError as e:
            logger.warning(f"DAILY_SUMMARY_LOG_ERROR | {f.name} | {e}")
    return res


def _errors(now: datetime, logs_dir: Path | None = None) -> str:
    if logs_dir is None:
        from shared.logging import LOGS_DIR
        logs_dir = LOGS_DIR
    res = scan_error_logs(Path(logs_dir), now - timedelta(hours=HOURS))
    out = ["⚠️ Ошибки в логах за 24 ч"]
    if not res:
        out.append("ошибок и предупреждений нет ✅")
    for svc, st in sorted(res.items(), key=lambda x: -(x[1]['errors'] * 1000 + x[1]['warnings'])):
        top = ', '.join(f"{k} ×{n}" for k, n in st['top'].most_common(3))
        out.append(f"{svc}: ERROR {st['errors']}, WARNING {st['warnings']} — {top}")
    return '\n'.join(out)


async def _users(pool, now: datetime) -> str:
    since = now - timedelta(hours=HOURS)
    u = await pool.fetchrow(f"""
        SELECT count(*) FILTER (WHERE last_seen >= $1) AS active, count(*) FILTER (WHERE first_seen >= $1) AS new,
               count(*) AS total FROM {Tables.USER_STATS}""", since)
    out = ["👥 Пользователи", f"Активных за сутки {u['active']}, новых {u['new']}, всего {u['total']}"]
    rows = await pool.fetch(f"""
        SELECT push_date, status, count(*) AS n FROM {Tables.PUSH_LOG}
        WHERE push_date = (SELECT max(push_date) FROM {Tables.PUSH_LOG}) GROUP BY 1, 2""")
    if rows:
        by = {r['status']: r['n'] for r in rows}
        d = rows[0]['push_date']
        out.append(f"Последний пуш ({d.day} {_MONTHS[d.month - 1]}): отправлено {by.get('sent', 0)}, "
                   f"заблокировали {by.get('blocked', 0)}, ошибок {by.get('failed', 0)}")
    return '\n'.join(out)


# ------------------------------------------------------------------ сборка

async def build_summary(pool, now: datetime | None = None, *, logs_dir: Path | None = None,
                        usage_path: Path | None = None) -> str:
    now = now or datetime.now(timezone.utc)
    sections = [_head(now)]
    for name, make in (
        ('сбор', lambda: _collection(pool, now)),
        ('сервисы', lambda: _services(pool, now)),
        ('ИИ', lambda: _ai(pool, now, usage_path)),
        ('ошибки', lambda: _sync(_errors, now, logs_dir)),
        ('пользователи', lambda: _users(pool, now)),
    ):
        try:
            sections.append(await make())
        except Exception as e:
            logger.error(f"DAILY_SUMMARY_SECTION_ERROR | {name} | {type(e).__name__}: {e}")
            sections.append(f"❌ Раздел «{name}» не собрался: {type(e).__name__}")
    text = '\n\n'.join(sections)
    return text if len(text) <= MAX_LEN else text[:MAX_LEN - 1] + '…'


async def _sync(fn, *args):
    return fn(*args)


async def send_daily_summary(bot, pool, chat_id: int | None = None) -> bool:
    """Отправляет сводку админу (или в chat_id по кнопке). Никогда не бросает исключений."""
    cfg = load_settings(config.get('daily_summary'))
    if chat_id is None and cfg['mode'] == 'off':
        logger.info("DAILY_SUMMARY_OFF")
        return False
    try:
        text = await build_summary(pool)
        await bot.send_message(chat_id=chat_id or config['telegram']['admin_user_id'], text=text)
        logger.info(f"DAILY_SUMMARY_SENT | chars={len(text)}")
        return True
    except Exception as e:
        logger.error(f"DAILY_SUMMARY_ERROR | {type(e).__name__}: {e}")
        return False
