import asyncio
import re
from datetime import datetime, date, timedelta
from zoneinfo import ZoneInfo
import json
from datetime import timezone
from db.cleanup import run_cleanup
from loguru import logger
from telegram import Update, InlineKeyboardMarkup, InlineKeyboardButton
from telegram.error import TelegramError
from telegram.ext import ContextTypes
from shared.config import config
from shared.tz import belgrade_today
from db.tables import Tables
from shared.constants import (
    ALERT_PREVIEW_LENGTH,
    EVENT_PREVIEW_LENGTH,
    EVENT_LIST_PREVIEW_LENGTH,
)
from bot.keyboards.carousel import carousel_row
from bot.handlers.contact import _require_admin, _edit_contact_window, escape_md
from bot.handlers.calendar import build_calendar, MONTHS_RU, parse_nav_target
from bot.handlers.events import EVENTS_CITY
from db.dedup_admin import (
    decision_for_loser, dependents_count, hide_record, make_ref, parse_ref, record_info, show_record,
)


BELGRADE_TZ = ZoneInfo('Europe/Belgrade')
UTC_TZ = ZoneInfo('UTC')

def _admin_back_button() -> list:
    return [InlineKeyboardButton('◀️ В админку', callback_data='admin_panel:main')]


def _menu_back_button() -> list:
    return [InlineKeyboardButton('🏠 В меню', callback_data='nav:menu')]


async def handle_admin_panel(
    update: Update,
    context: ContextTypes.DEFAULT_TYPE,
) -> None:
    query = update.callback_query
    await query.answer()

    if not await _require_admin(update):
        return

    chat_id = update.effective_chat.id
    menu_message_id = context.user_data.get('menu_message_id')

    keyboard = InlineKeyboardMarkup([
        [InlineKeyboardButton('🔄 Рестарт', callback_data='admin_panel:restart')],
        [InlineKeyboardButton('🧹 Очистка', callback_data='admin_panel:cleanup')],
        [InlineKeyboardButton('👁 Скрытые события', callback_data='admin_panel:hidden_events')],
        [InlineKeyboardButton('📢 Алерт', callback_data='admin_panel:alert')],
        [InlineKeyboardButton('📨 Предпросмотр пуша', callback_data='admin_panel:push_preview')],
        [InlineKeyboardButton('📋 Как дела', callback_data='admin_panel:status')],
        [InlineKeyboardButton('🧩 Запуск дедупа', callback_data='ddr:menu')],
        [InlineKeyboardButton('🪟 Режим категорий', callback_data='uim:menu')],
        [InlineKeyboardButton('🎬 Режим киноафиши', callback_data='cim:menu')],
        [InlineKeyboardButton('✏️ Новое сообщение', callback_data='admin_panel:new_event')],
        [InlineKeyboardButton('📤 Выгрузка пересмотров', callback_data='rvx:menu')],
        [InlineKeyboardButton('⭐ Перенос избранного (CSV)', callback_data='fvx:get')],
        [InlineKeyboardButton('🏠 В меню', callback_data='nav:menu')],
    ])

    await _edit_contact_window(
        context=context,
        chat_id=chat_id,
        menu_message_id=menu_message_id,
        text="⚙️ *Панель администратора*",
        keyboard=keyboard,
    )


async def handle_admin_restart(
    update: Update,
    context: ContextTypes.DEFAULT_TYPE,
) -> None:
    query = update.callback_query
    await query.answer()

    if not await _require_admin(update):
        return

    chat_id = update.effective_chat.id
    menu_message_id = context.user_data.get('menu_message_id')

    keyboard = InlineKeyboardMarkup([
        [
            InlineKeyboardButton('✅ Подтвердить', callback_data='admin_panel:restart_confirm'),
            InlineKeyboardButton('❌ Отмена', callback_data='admin_panel:main'),
        ],
    ])

    await _edit_contact_window(
        context=context,
        chat_id=chat_id,
        menu_message_id=menu_message_id,
        text=(
            "⚠️ *Перезапустить бота?*\n\n"
            "Бот будет недоступен ~10 секунд.\n"
            "Docker автоматически поднимет его."
        ),
        keyboard=keyboard,
    )


async def handle_admin_restart_confirm(
    update: Update,
    context: ContextTypes.DEFAULT_TYPE,
) -> None:
    query = update.callback_query
    await query.answer()

    if not await _require_admin(update):
        return

    await context.bot.send_message(
        chat_id=update.effective_chat.id,
        text="🔄 Перезапускаюсь..."
    )

    logger.info(f"RESTART | admin_id={update.effective_user.id}")

    asyncio.get_event_loop().stop()

async def handle_admin_push_preview(
    update: Update,
    context: ContextTypes.DEFAULT_TYPE,
) -> None:
    """Присылает админу пуш из его избранного (или образец), как его увидят пользователи. Журнал не пишется."""
    query = update.callback_query
    await query.answer()

    if not await _require_admin(update):
        return

    from bot.notifications.push import send_preview
    chat_id = update.effective_chat.id
    pool = context.bot_data.get('pool')
    try:
        result = await send_preview(context.bot, pool, chat_id)
    except Exception as e:
        logger.error(f"PUSH_PREVIEW_ERROR | {type(e).__name__}: {e}")
        result = f'Ошибка предпросмотра: {type(e).__name__}'
    if not result.startswith('Отправлено'):
        await context.bot.send_message(chat_id=chat_id, text=result)


async def handle_admin_status(
    update: Update,
    context: ContextTypes.DEFAULT_TYPE,
) -> None:
    """Сводка «как дела» по запросу админа (то же сообщение, что приходит по расписанию)."""
    query = update.callback_query
    await query.answer()

    if not await _require_admin(update):
        return

    from bot.notifications.daily_summary import send_daily_summary
    chat_id = update.effective_chat.id
    ok = await send_daily_summary(context.bot, context.bot_data.get('pool'), chat_id=chat_id)
    if not ok:
        await context.bot.send_message(chat_id=chat_id, text='Не удалось собрать сводку, подробности в логе (DAILY_SUMMARY_ERROR).')


async def handle_admin_cleanup(
    update: Update,
    context: ContextTypes.DEFAULT_TYPE,
) -> None:
    query = update.callback_query
    await query.answer()

    if not await _require_admin(update):
        return

    chat_id = update.effective_chat.id
    menu_message_id = context.user_data.get('menu_message_id')
    cfg = config.get('cleanup', {})

    keyboard = InlineKeyboardMarkup([
        [
            InlineKeyboardButton('✅ Подтвердить', callback_data='admin_panel:cleanup_confirm'),
            InlineKeyboardButton('❌ Отмена', callback_data='admin_panel:main'),
        ],
    ])

    await _edit_contact_window(
        context=context,
        chat_id=chat_id,
        menu_message_id=menu_message_id,
        text=(
            "⚠️ *Запустить очистку БД?*\n\n"
            "Будут удалены:\n"
            f"• события старше {cfg.get('event_cleanup_days', 30)} дней\n"
            f"• события без даты старше {cfg.get('no_date_cleanup_days', 7)} дней"
        ),
        keyboard=keyboard,
    )


async def handle_admin_cleanup_confirm(
    update: Update,
    context: ContextTypes.DEFAULT_TYPE,
) -> None:
    query = update.callback_query
    await query.answer()

    if not await _require_admin(update):
        return

    pool = context.bot_data.get('pool')
    chat_id = update.effective_chat.id
    menu_message_id = context.user_data.get('menu_message_id')

    result = await run_cleanup(pool)

    keyboard = InlineKeyboardMarkup([
        [InlineKeyboardButton('◀️ В админку', callback_data='admin_panel:main')],
    ])

    await _edit_contact_window(
        context=context,
        chat_id=chat_id,
        menu_message_id=menu_message_id,
        text=(
            "✅ *Очистка выполнена:*\n\n"
            f"• удалено {result['dated']} событий с датой\n"
            f"• удалено {result['no_date']} событий без даты"
        ),
        keyboard=keyboard,
    )

    logger.info(f"CLEANUP_MANUAL | admin_id={update.effective_user.id} | result={result}")


async def handle_admin_hidden_events(
    update: Update,
    context: ContextTypes.DEFAULT_TYPE,
) -> None:
    query = update.callback_query
    await query.answer()

    if not await _require_admin(update):
        return

    today = belgrade_today()
    context.user_data['admin_hidden_year'] = today.year
    context.user_data['admin_hidden_month'] = today.month

    await _show_admin_hidden_calendar(update, context)


async def _show_admin_hidden_calendar(
    update: Update,
    context: ContextTypes.DEFAULT_TYPE,
) -> None:
    pool = context.bot_data.get('pool')
    chat_id = update.effective_chat.id
    menu_message_id = context.user_data.get('menu_message_id')

    year = context.user_data.get('admin_hidden_year', belgrade_today().year)
    month = context.user_data.get('admin_hidden_month', belgrade_today().month)

    # скрытые тоже: админ ищет именно их. События сайтов — те же, что видят пользователи (Белград)
    row = await pool.fetchrow(f"""
            SELECT
                array_agg(DISTINCT d) as dates,
                MAX(d) as max_date
            FROM (
                SELECT date AS d FROM {Tables.MESSAGES}
                WHERE date IS NOT NULL AND date >= (now() AT TIME ZONE 'Europe/Belgrade')::date
                UNION ALL
                SELECT starts_at FROM {Tables.EVENTS}
                WHERE starts_at >= (now() AT TIME ZONE 'Europe/Belgrade')::date AND city = $1
            ) t
        """, EVENTS_CITY)
    dates_with_events = set(row['dates'] or [])
    max_date = row['max_date'] if row and row['max_date'] else belgrade_today()

    keyboard = build_calendar(
        year=year,
        month=month,
        dates_with_events=dates_with_events,
        max_date=max_date,
        callback_prefix='admin_hidden_cal',
        nav_prefix='admin_hidden_nav',
    )
    keyboard.append([InlineKeyboardButton('◀️ В админку', callback_data='admin_panel:main')])

    await _edit_contact_window(
        context=context,
        chat_id=chat_id,
        menu_message_id=menu_message_id,
        text=f"👁 *Скрытые события — выберите дату:*\n\n{MONTHS_RU[month]} {year}",
        keyboard=InlineKeyboardMarkup(keyboard),
    )


async def handle_admin_hidden_nav(
    update: Update,
    context: ContextTypes.DEFAULT_TYPE,
) -> None:
    query = update.callback_query

    parts = query.data.split(':')
    year = context.user_data.get('admin_hidden_year', belgrade_today().year)
    month = context.user_data.get('admin_hidden_month', belgrade_today().month)
    target = parse_nav_target(parts[1:], year, month)
    if target is None:
        await query.answer()
        return
    year, month, toast = target
    await query.answer(toast)

    if not await _require_admin(update):
        return

    context.user_data['admin_hidden_year'] = year
    context.user_data['admin_hidden_month'] = month

    await _show_admin_hidden_calendar(update, context)


async def handle_admin_hidden_date(
    update: Update,
    context: ContextTypes.DEFAULT_TYPE,
) -> None:
    query = update.callback_query
    await query.answer()

    if not await _require_admin(update):
        return

    pool = context.bot_data.get('pool')

    try:
        date_str = query.data.split(':', 1)[1]
        selected_date = date.fromisoformat(date_str)
    except (IndexError, ValueError):
        await query.answer('Неверная дата', show_alert=True)
        return

    # сначала посты каналов, затем события сайтов — как в ленте пользователя
    rows = await pool.fetch(f"""
        SELECT 0 AS ord, 'm' AS kind, surrogate_id AS id, created_at FROM {Tables.MESSAGES}
        WHERE date = $1
        UNION ALL
        SELECT 1, 'e', id, created_at FROM {Tables.EVENTS}
        WHERE starts_at = $1 AND city = $2
        ORDER BY ord, created_at, id
    """, selected_date, EVENTS_CITY)

    if not rows:
        await _edit_contact_window(
            context=context,
            chat_id=update.effective_chat.id,
            menu_message_id=context.user_data.get('menu_message_id'),
            text="🤷 На выбранную дату событий нет.",
            keyboard=InlineKeyboardMarkup([
                [InlineKeyboardButton('📅 Выбрать другую дату', callback_data='admin_panel:hidden_events')],
                [InlineKeyboardButton('◀️ В админку', callback_data='admin_panel:main')],
            ]),
        )
        return

    context.user_data['admin_hidden_event_ids'] = [make_ref(r['kind'], r['id']) for r in rows]
    context.user_data['admin_hidden_event_index'] = 0

    await _show_admin_hidden_event(update, context, pool)


async def _show_admin_hidden_event(
    update: Update,
    context: ContextTypes.DEFAULT_TYPE,
    pool,
) -> None:
    chat_id = update.effective_chat.id
    menu_message_id = context.user_data.get('menu_message_id')
    event_ids = context.user_data.get('admin_hidden_event_ids', [])
    idx = context.user_data.get('admin_hidden_event_index', 0)

    if not event_ids or idx >= len(event_ids):
        return

    ref = event_ids[idx]
    parsed = parse_ref(ref)
    info = await record_info(pool, *parsed) if parsed else None

    if not info:
        context.user_data['admin_hidden_event_ids'] = [r for r in event_ids if r != ref]
        context.user_data['admin_hidden_event_index'] = max(0, min(idx, len(event_ids) - 2))
        if len(event_ids) > 1:
            await _show_admin_hidden_event(update, context, pool)
        return

    status = '🚫 Скрытое' if info['hidden'] else '👁 Видимое'
    lines = [
        f"📅 {info['day']} · {'📨 пост' if info['kind'] == 'm' else '🌐 событие'} · {escape_md(info['source'])}",
        f"Статус: {status}",
    ]
    if info['hidden']:
        dec = await decision_for_loser(pool, info['kind'], info['id'])
        if dec:
            win = await record_info(pool, dec['winner_kind'], dec['winner_id'])
            who = escape_md(win['source']) if win else 'удалённой записи'
            lines.append(f"🤖 Скрыто AI как дубль записи {who}"
                         + (f"\nПричина: {escape_md(dec['reason'])}" if dec['reason'] else ''))
        else:
            lines.append("✋ Скрыто вручную")
    else:
        n = await dependents_count(pool, info['kind'], info['id'])
        if n:
            lines.append(f"ℹ️ Победитель: в её пользу скрыто дублей — {n}. "
                         f"Если скрыть её вручную, они снова станут видны.")
    notice = context.user_data.pop('admin_hidden_notice', None)
    if notice:
        lines.insert(0, f"✅ {escape_md(notice)}")
    text = "\n".join(lines) + f"\n\n{escape_md(info['text'][:EVENT_LIST_PREVIEW_LENGTH])}"

    hide_show_btn = (
        InlineKeyboardButton('✅ Показать для всех', callback_data=f'admin_hidden:show:{ref}')
        if info['hidden'] else
        InlineKeyboardButton('🚫 Скрыть для всех', callback_data=f'admin_hidden:hide:{ref}')
    )

    nav_row = carousel_row(idx, len(event_ids), 'admin_hidden_event:prev', 'admin_hidden_event:next')

    keyboard = InlineKeyboardMarkup(([nav_row] if nav_row else []) + [
        [hide_show_btn],
        [InlineKeyboardButton('📅 Другая дата', callback_data='admin_panel:hidden_events')],
        [InlineKeyboardButton('◀️ В админку', callback_data='admin_panel:main')],
    ])

    await _edit_contact_window(
        context=context,
        chat_id=chat_id,
        menu_message_id=menu_message_id,
        text=text,
        keyboard=keyboard,
    )


async def handle_admin_hidden_event_nav(
    update: Update,
    context: ContextTypes.DEFAULT_TYPE,
) -> None:
    query = update.callback_query

    if not await _require_admin(update):
        await query.answer()
        return

    pool = context.bot_data.get('pool')
    parts = query.data.split(':')
    direction = parts[1]

    event_ids = context.user_data.get('admin_hidden_event_ids', [])
    idx = context.user_data.get('admin_hidden_event_index', 0)

    toast = None
    if len(event_ids) > 1 and direction in ('prev', 'next'):
        if direction == 'prev':
            toast = '🔁 К концу списка' if idx == 0 else None
            idx = len(event_ids) - 1 if idx == 0 else idx - 1
        else:
            toast = '🔁 К началу списка' if idx >= len(event_ids) - 1 else None
            idx = 0 if idx >= len(event_ids) - 1 else idx + 1
        context.user_data['admin_hidden_event_index'] = idx
    await query.answer(toast)

    await _show_admin_hidden_event(update, context, pool)


async def handle_admin_hidden_action(
    update: Update,
    context: ContextTypes.DEFAULT_TYPE,
) -> None:
    query = update.callback_query
    await query.answer()

    if not await _require_admin(update):
        return

    pool = context.bot_data.get('pool')
    parts = query.data.split(':')

    parsed = parse_ref(parts[2]) if len(parts) >= 3 else None
    if parsed is None:
        await query.answer('Неверный запрос', show_alert=True)
        return

    action = parts[1]
    if action not in ('hide', 'show'):
        await query.answer('Неверное действие', show_alert=True)
        return

    admin_id = update.effective_user.id
    kind, rid = parsed
    if action == 'hide':
        outcome = await hide_record(pool, kind, rid, admin_id)
    else:
        outcome = await show_record(pool, kind, rid, admin_id)    # скрытую AI запись закрепляет как reverted

    logger.info(
        f"ADMIN_HIDDEN_ACTION | admin_id={admin_id} | action={action} | record={parts[2]} | ok={outcome.ok}"
    )
    context.user_data['admin_hidden_notice'] = outcome.text

    await _show_admin_hidden_event(update, context, pool)


async def handle_admin_alert(
    update: Update,
    context: ContextTypes.DEFAULT_TYPE,
) -> None:
    """REQ-ADMIN-04: подменю алерта."""
    query = update.callback_query
    await query.answer()

    if not await _require_admin(update):
        return

    chat_id = update.effective_chat.id
    menu_message_id = context.user_data.get('menu_message_id')

    keyboard = InlineKeyboardMarkup([
        [
            InlineKeyboardButton('✏️ Новое', callback_data='admin_alert:new'),
            InlineKeyboardButton('📋 Из базы', callback_data='admin_alert:from_db'),
        ],
        [InlineKeyboardButton('◀️ В админку', callback_data='admin_panel:main')],
    ])

    await _edit_contact_window(
        context=context,
        chat_id=chat_id,
        menu_message_id=menu_message_id,
        text="📢 *Алерт для всех пользователей*\n\nВыберите источник:",
        keyboard=keyboard,
    )


async def handle_admin_alert_new(
    update: Update,
    context: ContextTypes.DEFAULT_TYPE,
) -> None:
    query = update.callback_query
    await query.answer()

    if not await _require_admin(update):
        return

    context.user_data['alert_mode'] = 'text'
    context.user_data['alert_source'] = 'new'

    await context.bot.send_message(
        chat_id=update.effective_chat.id,
        text="✏️ Введите текст алерта.\nДля отмены отправьте /cancel"
    )


async def handle_admin_alert_from_db(
    update: Update,
    context: ContextTypes.DEFAULT_TYPE,
) -> None:
    query = update.callback_query
    await query.answer()

    if not await _require_admin(update):
        return

    context.user_data['alert_mode'] = 'date'
    context.user_data['alert_source'] = 'from_db'

    await context.bot.send_message(
        chat_id=update.effective_chat.id,
        text="📋 Введите дату в формате ДД.ММ.ГГГГ.\nДля отмены отправьте /cancel"
    )


async def handle_admin_alert_send_now(
    update: Update,
    context: ContextTypes.DEFAULT_TYPE,
) -> None:
    query = update.callback_query
    await query.answer()

    if not await _require_admin(update):
        return

    context.user_data['alert_scheduled_at'] = datetime.now(UTC_TZ)
    await _show_alert_confirm(update, context)


async def handle_admin_alert_schedule(
    update: Update,
    context: ContextTypes.DEFAULT_TYPE,
) -> None:
    query = update.callback_query
    await query.answer()

    if not await _require_admin(update):
        return

    context.user_data['alert_mode'] = 'time'

    await context.bot.send_message(
        chat_id=update.effective_chat.id,
        text="⏰ Введите время отправки в формате ЧЧ:ММ (по Белграду).\nДля отмены отправьте /cancel"
    )


async def _show_alert_confirm(
    update: Update,
    context: ContextTypes.DEFAULT_TYPE,
) -> None:
    chat_id = update.effective_chat.id
    menu_message_id = context.user_data.get('menu_message_id')
    alert_text = context.user_data.get('alert_text', '')
    scheduled_at = context.user_data.get('alert_scheduled_at')

    belgrade_time = scheduled_at.astimezone(BELGRADE_TZ)
    now_belgrade = datetime.now(BELGRADE_TZ)

    if (belgrade_time - now_belgrade).total_seconds() < 60:
        time_str = "сейчас"
    else:
        time_str = f"{belgrade_time.strftime('%H:%M')} по Белграду"

    keyboard = InlineKeyboardMarkup([
        [
            InlineKeyboardButton('✅ Подтвердить', callback_data='admin_alert:confirm'),
            InlineKeyboardButton('❌ Отмена', callback_data='admin_panel:main'),
        ],
    ])

    await _edit_contact_window(
        context=context,
        chat_id=chat_id,
        menu_message_id=menu_message_id,
        text=(
            "⚠️ *Подтвердить отправку алерта?*\n\n"
            f"Текст: {escape_md(alert_text[:ALERT_PREVIEW_LENGTH])}\n\n"
            f"Время: {time_str}"
        ),
        keyboard=keyboard,
    )


async def handle_admin_alert_confirm(
    update: Update,
    context: ContextTypes.DEFAULT_TYPE,
) -> None:
    query = update.callback_query
    await query.answer()

    if not await _require_admin(update):
        return

    pool = context.bot_data.get('pool')
    chat_id = update.effective_chat.id
    menu_message_id = context.user_data.get('menu_message_id')

    alert_text = context.user_data.get('alert_text', '').strip()
    scheduled_at = context.user_data.get('alert_scheduled_at')
    source = context.user_data.get('alert_source', 'new')
    msg_surrogate_id = context.user_data.get('alert_msg_sid')

    if not alert_text:
        await _edit_contact_window(
            context=context,
            chat_id=chat_id,
            menu_message_id=menu_message_id,
            text="❌ *Текст алерта не может быть пустым.*",
            keyboard=InlineKeyboardMarkup([[
                InlineKeyboardButton('◀️ В админку', callback_data='admin_panel:main'),
            ]]),
        )
        return

    existing = await pool.fetchval(f"""
        SELECT id FROM {Tables.SCHEDULED_ALERTS}
        WHERE text = $1 AND scheduled_at = $2 AND sent_at IS NULL
        AND created_at > NOW() - INTERVAL '10 seconds'
    """, alert_text, scheduled_at)

    if existing:
        logger.warning(
            f"ALERT_DUPLICATE_PREVENTED | admin_id={update.effective_user.id} | "
            f"existing_id={existing}"
        )
    else:
        await pool.execute(f"""
            INSERT INTO {Tables.SCHEDULED_ALERTS}
            (text, scheduled_at, source, msg_surrogate_id)
            VALUES ($1, $2, $3, $4)
        """, alert_text, scheduled_at, source, msg_surrogate_id)

    for key in ['alert_mode', 'alert_text', 'alert_source', 'alert_msg_sid',
                'alert_scheduled_at', 'alert_event_ids', 'alert_event_index']:
        context.user_data.pop(key, None)

    logger.info(
        f"ALERT_SCHEDULED | admin_id={update.effective_user.id} | "
        f"scheduled_at={scheduled_at} | source={source}"
    )

    keyboard = InlineKeyboardMarkup([
        [InlineKeyboardButton('◀️ В админку', callback_data='admin_panel:main')],
    ])

    await _edit_contact_window(
        context=context,
        chat_id=chat_id,
        menu_message_id=menu_message_id,
        text="✅ *Алерт запланирован.*",
        keyboard=keyboard,
    )


async def handle_admin_new_event(
    update: Update,
    context: ContextTypes.DEFAULT_TYPE,
) -> None:
    query = update.callback_query
    await query.answer()

    if not await _require_admin(update):
        return

    context.user_data['new_event_mode'] = 'text'

    await context.bot.send_message(
        chat_id=update.effective_chat.id,
        text="✏️ Введите текст события.\nДля отмены отправьте /cancel"
    )


async def handle_admin_new_event_confirm(
    update: Update,
    context: ContextTypes.DEFAULT_TYPE,
) -> None:
    query = update.callback_query
    await query.answer()

    if not await _require_admin(update):
        return

    chat_id = update.effective_chat.id
    menu_message_id = context.user_data.get('menu_message_id')
    event_text = context.user_data.get('new_event_text', '')
    event_date = context.user_data.get('new_event_date')

    keyboard = InlineKeyboardMarkup([
        [
            InlineKeyboardButton('✅ Сохранить', callback_data='admin_new_event:save'),
            InlineKeyboardButton('❌ Отмена', callback_data='admin_panel:main'),
        ],
    ])

    await _edit_contact_window(
        context=context,
        chat_id=chat_id,
        menu_message_id=menu_message_id,
        text=(
            "⚠️ *Сохранить событие в БД?*\n\n"
            f"Текст: {escape_md(event_text[:EVENT_PREVIEW_LENGTH])}\n\n"
            f"Дата: {event_date}"
        ),
        keyboard=keyboard,
    )


async def handle_admin_new_event_save(
    update: Update,
    context: ContextTypes.DEFAULT_TYPE,
) -> None:
    query = update.callback_query
    await query.answer()

    if not await _require_admin(update):
        return

    pool = context.bot_data.get('pool')
    chat_id = update.effective_chat.id
    menu_message_id = context.user_data.get('menu_message_id')

    event_text = context.user_data.get('new_event_text', '')
    event_date = context.user_data.get('new_event_date')

    published_at = datetime.now(timezone.utc)

    # Уникальный id для ручных записей: отрицательный timestamp в миллисекундах.
    # Отрицательный — чтобы не пересекаться с настоящими Telegram message ID
    # (всегда положительные). Раньше тут был фиксированный id=0, что нарушало
    # UNIQUE (id, position) constraint и не позволяло создать второе ручное событие.
    manual_id = -int(datetime.now(timezone.utc).timestamp() * 1000)

    await pool.execute(f"""
        INSERT INTO {Tables.MESSAGES} (
            id, position, channel_id, text, entities,
            date, published_at
        ) VALUES ($1, $2, $3, $4, $5, $6, $7)
        ON CONFLICT DO NOTHING
    """,
        manual_id,
        0,          # position
        0,          # channel_id = 0 для ручных записей
        event_text,
        json.dumps([]),
        event_date,
        published_at,
    )

    context.user_data.pop('new_event_mode', None)
    context.user_data.pop('new_event_text', None)
    context.user_data.pop('new_event_date', None)

    logger.info(
        f"NEW_EVENT_SAVED | admin_id={update.effective_user.id} | "
        f"date={event_date} | text={event_text[:50]!r}"
    )

    keyboard = InlineKeyboardMarkup([
        [InlineKeyboardButton('◀️ В админку', callback_data='admin_panel:main')],
    ])

    await _edit_contact_window(
        context=context,
        chat_id=chat_id,
        menu_message_id=menu_message_id,
        text="✅ *Событие сохранено в БД.*",
        keyboard=keyboard,
    )


async def handle_admin_text_input(
    update: Update,
    context: ContextTypes.DEFAULT_TYPE,
) -> bool:
    pool = context.bot_data.get('pool')
    user_id = update.effective_user.id
    admin_id = config['telegram']['admin_user_id']
    text = update.message.text

    if user_id != admin_id:
        return False

    new_event_mode = context.user_data.get('new_event_mode')
    if new_event_mode == 'text':
        context.user_data['new_event_text'] = text
        context.user_data['new_event_mode'] = 'date'
        await update.message.reply_text(
            "📅 Введите дату в формате ДД.ММ.ГГГГ.\n"
            "Для отмены отправьте /cancel"
        )
        return True

    elif new_event_mode == 'date':
        parsed_date = _parse_date_input(text)
        if not parsed_date:
            await update.message.reply_text(
                "❌ Неверный формат даты. Введите в формате ДД.ММ.ГГГГ"
            )
            return True
        context.user_data['new_event_date'] = parsed_date
        context.user_data['new_event_mode'] = None
        await _show_new_event_confirm(update, context)
        return True

    alert_mode = context.user_data.get('alert_mode')
    if alert_mode == 'text':
        context.user_data['alert_text'] = text
        context.user_data['alert_mode'] = None
        await _show_alert_time_choice(update, context)
        return True

    elif alert_mode == 'date':
        parsed_date = _parse_date_input(text)
        if not parsed_date:
            await update.message.reply_text(
                "❌ Неверный формат даты. Введите в формате ДД.ММ.ГГГГ"
            )
            return True
        rows = await pool.fetch(f"""
            SELECT surrogate_id FROM {Tables.MESSAGES}
            WHERE date = $1
            AND hidden_by_admin = FALSE
            ORDER BY created_at
        """, parsed_date)

        if not rows:
            await update.message.reply_text(
                f"❌ На дату {text} событий не найдено."
            )
            return True

        context.user_data['alert_event_ids'] = [r['surrogate_id'] for r in rows]
        context.user_data['alert_event_index'] = 0
        context.user_data['alert_mode'] = None
        await _show_alert_event_picker(update, context, pool)
        return True

    elif alert_mode == 'time':
        parsed_time = _parse_time_input(text)
        if not parsed_time:
            await update.message.reply_text(
                "❌ Неверный формат времени. Введите в формате ЧЧ:ММ"
            )
            return True

        now_belgrade = datetime.now(BELGRADE_TZ)
        scheduled_belgrade = now_belgrade.replace(
            hour=parsed_time[0],
            minute=parsed_time[1],
            second=0,
            microsecond=0,
        )
        if scheduled_belgrade <= now_belgrade:
            scheduled_belgrade += timedelta(days=1)

        context.user_data['alert_scheduled_at'] = scheduled_belgrade.astimezone(UTC_TZ)
        context.user_data['alert_mode'] = None
        await _show_alert_confirm(update, context)
        return True

    return False


async def _show_new_event_confirm(
    update: Update,
    context: ContextTypes.DEFAULT_TYPE,
) -> None:
    chat_id = update.effective_chat.id
    menu_message_id = context.user_data.get('menu_message_id')
    event_text = context.user_data.get('new_event_text', '')
    event_date = context.user_data.get('new_event_date')

    keyboard = InlineKeyboardMarkup([
        [
            InlineKeyboardButton('✅ Сохранить', callback_data='admin_new_event:save'),
            InlineKeyboardButton('❌ Отмена', callback_data='admin_panel:main'),
        ],
    ])

    text = (
        "⚠️ *Сохранить событие в БД?*\n\n"
        f"Текст: {escape_md(event_text[:EVENT_PREVIEW_LENGTH])}\n\n"
        f"Дата: {event_date}"
    )

    if menu_message_id:
        await context.bot.edit_message_text(
            chat_id=chat_id,
            message_id=menu_message_id,
            text=text,
            reply_markup=keyboard,
            parse_mode='Markdown',
        )
    else:
        await update.message.reply_text(
            text=text,
            reply_markup=keyboard,
            parse_mode='Markdown',
        )


async def _show_alert_time_choice(
    update: Update,
    context: ContextTypes.DEFAULT_TYPE,
) -> None:
    chat_id = update.effective_chat.id
    menu_message_id = context.user_data.get('menu_message_id')
    alert_text = context.user_data.get('alert_text', '')

    keyboard = InlineKeyboardMarkup([
        [
            InlineKeyboardButton('📨 Отправить сейчас', callback_data='admin_alert:send_now'),
            InlineKeyboardButton('⏰ Запланировать', callback_data='admin_alert:schedule'),
        ],
        [InlineKeyboardButton('❌ Отмена', callback_data='admin_panel:main')],
    ])

    if menu_message_id:
        try:
            await context.bot.edit_message_text(
                chat_id=chat_id,
                message_id=menu_message_id,
                text=(
                    f"📢 *Алерт готов:*\n\n"
                    f"{escape_md(alert_text[:ALERT_PREVIEW_LENGTH])}\n\n"
                    f"Когда отправить?"
                ),
                reply_markup=keyboard,
                parse_mode='Markdown',
            )
            return
        except TelegramError:
            pass

    sent = await update.message.reply_text(
        text=(
            f"📢 *Алерт готов:*\n\n"
            f"{escape_md(alert_text[:ALERT_PREVIEW_LENGTH])}\n\n"
            f"Когда отправить?"
        ),
        reply_markup=keyboard,
        parse_mode='Markdown',
    )
    context.user_data['menu_message_id'] = sent.message_id


async def _show_alert_event_picker(
    update: Update,
    context: ContextTypes.DEFAULT_TYPE,
    pool,
) -> None:
    chat_id = update.effective_chat.id
    menu_message_id = context.user_data.get('menu_message_id')
    event_ids = context.user_data.get('alert_event_ids', [])
    idx = context.user_data.get('alert_event_index', 0)

    if not event_ids:
        return

    surrogate_id = event_ids[idx]
    row = await pool.fetchrow(f"""
        SELECT surrogate_id, text, date
        FROM {Tables.MESSAGES}
        WHERE surrogate_id = $1
    """, surrogate_id)

    if not row:
        return

    pick_nav = carousel_row(idx, len(event_ids), 'admin_alert_pick:prev', 'admin_alert_pick:next')
    keyboard = InlineKeyboardMarkup(([pick_nav] if pick_nav else []) + [
        [InlineKeyboardButton('✅ Выбрать это событие', callback_data=f'admin_alert_pick:select:{surrogate_id}')],
        [InlineKeyboardButton('❌ Отмена', callback_data='admin_panel:main')],
    ])

    text = (
        f"📋 *Выберите событие:*\n\n"
        f"📅 {row['date']}\n\n"
        f"{escape_md(row['text'][:EVENT_LIST_PREVIEW_LENGTH])}"
    )

    if menu_message_id:
        try:
            await context.bot.edit_message_text(
                chat_id=chat_id,
                message_id=menu_message_id,
                text=text,
                reply_markup=keyboard,
                parse_mode='Markdown',
            )
            return
        except TelegramError:
            pass

    sent = await update.message.reply_text(
        text=text,
        reply_markup=keyboard,
        parse_mode='Markdown',
    )
    context.user_data['menu_message_id'] = sent.message_id


async def handle_admin_alert_pick_nav(
    update: Update,
    context: ContextTypes.DEFAULT_TYPE,
) -> None:
    query = update.callback_query
    await query.answer()

    if not await _require_admin(update):
        return

    pool = context.bot_data.get('pool')
    parts = query.data.split(':')
    action = parts[1]

    event_ids = context.user_data.get('alert_event_ids', [])
    idx = context.user_data.get('alert_event_index', 0)

    if action == 'prev' and idx > 0:
        context.user_data['alert_event_index'] = idx - 1
    elif action == 'next' and idx < len(event_ids) - 1:
        context.user_data['alert_event_index'] = idx + 1
    elif action == 'select':
        if len(parts) < 3 or not parts[2].isdigit():
            return
        surrogate_id = int(parts[2])
        row = await pool.fetchrow(f"""
                    SELECT text FROM {Tables.MESSAGES} WHERE surrogate_id = $1
                """, surrogate_id)
        if row:
            context.user_data['alert_text'] = row['text']
            context.user_data['alert_msg_sid'] = surrogate_id
            await _show_alert_time_choice(update, context)
            return

    await _show_alert_event_picker(update, context, pool)


def _parse_date_input(text: str):
    from datetime import date
    m = re.match(r'^(\d{2})\.(\d{2})\.(\d{4})$', text.strip())
    if not m:
        return None
    try:
        return date(int(m.group(3)), int(m.group(2)), int(m.group(1)))
    except ValueError:
        return None


def _parse_time_input(text: str):
    import re
    m = re.match(r'^(\d{1,2}):(\d{2})$', text.strip())
    if not m:
        return None
    hour, minute = int(m.group(1)), int(m.group(2))
    if 0 <= hour <= 23 and 0 <= minute <= 59:
        return (hour, minute)
    return None
