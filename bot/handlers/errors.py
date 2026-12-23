"""Общий обработчик ошибок бота (#47): лог с трейсбеком, тихий ответ на кнопку и алерт админу.

Алерт одинаковой ошибки (тип + место в коде) приходит сразу в первый раз, дальше не чаще
`error_alerts.min_interval_minutes` (по умолчанию 60) с пометкой «ещё N раз». Безобидные сбои Telegram
(устаревшая кнопка, «message is not modified», сеть, заблокированный бот) только пишутся в лог.
Тексты сообщений пользователей в алерт не попадают — только тип апдейта, callback_data и id.
"""
from __future__ import annotations

import time
import traceback

from loguru import logger
from telegram import Update
from telegram.error import BadRequest, Conflict, Forbidden, NetworkError, RetryAfter
from telegram.ext import ContextTypes

from shared.config import config

DEFAULT_INTERVAL_MIN = 60
HARMLESS_BAD_REQUEST = (
    'message is not modified', 'query is too old', 'query id is invalid', 'message to edit not found',
    'message to delete not found', "message can't be edited", "message can't be deleted",
)


def is_harmless(err: BaseException | None) -> bool:
    if err is None:
        return False
    if isinstance(err, BadRequest):                  # BadRequest — подкласс NetworkError, разбираем его первым
        text = str(err).lower()
        return any(s in text for s in HARMLESS_BAD_REQUEST)
    return isinstance(err, (Forbidden, NetworkError, RetryAfter, Conflict))     # NetworkError включает TimedOut


def error_location(err: BaseException) -> str:
    """Последний кадр трейсбека из кода проекта (не из библиотек): «bot/handlers/x.py:12 in func»."""
    frames = [f for f in traceback.extract_tb(err.__traceback__) if 'site-packages' not in f.filename]
    if not frames:
        return 'неизвестно'
    f = frames[-1]
    name = f.filename.replace('\\', '/')
    for root in ('/app/', 'wheretobot/'):
        if root in name:
            name = name.split(root, 1)[1]
            break
    return f"{name}:{f.lineno} in {f.name}"


def describe_update(update) -> str:
    if not isinstance(update, Update):
        return 'не апдейт Telegram'
    uid = update.effective_user.id if update.effective_user else '?'
    if update.callback_query:
        return f"кнопка «{(update.callback_query.data or '')[:60]}», user {uid}"
    if update.message:
        kind = 'команда' if (update.message.text or '').startswith('/') else 'сообщение'
        cmd = (update.message.text or '').split()[0][:30] if kind == 'команда' else ''
        return f"{kind} {cmd}".strip() + f", user {uid}"
    return f"апдейт другого типа, user {uid}"


class AlertThrottle:
    """Первый алерт по ключу — сразу, дальше не чаще раза в interval секунд; подавленные считаются."""

    def __init__(self):
        self._last: dict[str, float] = {}
        self._suppressed: dict[str, int] = {}

    def check(self, key: str, interval: float, now: float | None = None) -> tuple[bool, int]:
        now = time.time() if now is None else now
        last = self._last.get(key)
        if last is not None and now - last < interval:
            self._suppressed[key] = self._suppressed.get(key, 0) + 1
            return False, 0
        self._last[key] = now
        if len(self._last) > 500:                       # защита памяти
            self._last = {key: now}
            self._suppressed = {}
        return True, self._suppressed.pop(key, 0)


throttle = AlertThrottle()


def settings() -> dict:
    raw = config.get('error_alerts') or {}
    try:
        minutes = float(raw.get('min_interval_minutes', DEFAULT_INTERVAL_MIN))
    except (TypeError, ValueError):
        minutes = DEFAULT_INTERVAL_MIN
    enabled = raw.get('enabled', True)
    return {'enabled': bool(enabled), 'interval': max(1.0, minutes) * 60}


def build_alert(err: BaseException, update, suppressed: int = 0) -> str:
    lines = [f"🔴 Ошибка в боте: {type(err).__name__}: {str(err)[:200]}",
             f"Место: {error_location(err)}",
             f"Апдейт: {describe_update(update)}"]
    if suppressed:
        lines.append(f"Ещё {suppressed} раз с прошлого алерта")
    return '\n'.join(lines)


async def handle_error(update: object, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Никогда не бросает исключений."""
    err = context.error
    try:
        if err is None:
            return
        if is_harmless(err):
            logger.info(f"BOT_ERROR_HARMLESS | {type(err).__name__}: {str(err)[:150]}")
            return
        logger.opt(exception=err).error(
            f"BOT_ERROR | {type(err).__name__}: {str(err)[:300]} | at={error_location(err)} | {describe_update(update)}")
        if isinstance(update, Update) and update.callback_query:
            try:
                await update.callback_query.answer()        # кнопка не должна «крутиться»
            except Exception:
                pass
        s = settings()
        if not s['enabled'] or config.get('env') == 'local':
            return
        send, suppressed = throttle.check(f"{type(err).__name__}@{error_location(err)}", s['interval'])
        if send:
            await context.bot.send_message(chat_id=config['telegram']['admin_user_id'],
                                           text=build_alert(err, update, suppressed))
    except Exception as e:
        logger.error(f"BOT_ERROR_HANDLER_FAILED | {type(e).__name__}: {e}")
