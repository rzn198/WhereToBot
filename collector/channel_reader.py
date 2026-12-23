import asyncio
import json
import asyncpg
from dataclasses import replace
from datetime import date, datetime, timedelta, timezone
from loguru import logger
from telegram.error import TelegramError
from telethon import TelegramClient
from telethon.errors import RPCError
from telethon.tl.types import Message

from collector.parsers.zarko_tusic import ZarkoTusicParser
from collector.parsers.running_beg import RunningBegParser
from db.ai_seen import load_seen, mark_seen, text_hash
from collector.ai.service import ai_service
from collector import digest_split
from collector.categorizer_v2 import categorize
from shared.categories import normalize_categories
from shared.config import config
from db.tables import Tables
from collector.parsers.base import ParsedEvent
from collector.parsers.default import DefaultParser


PARSER_REGISTRY: dict[str, type] = {
    'default': DefaultParser,
    'zarko_tusic': ZarkoTusicParser,
    'running_beg': RunningBegParser,
}


def get_parser_for_channel(channel: str):
    custom = config.get('channels', {}).get('custom', [])
    for entry in custom:
        if entry['name'].lstrip('@') == channel.lstrip('@'):
            parser_name = entry['parser']
            parser_class = PARSER_REGISTRY.get(parser_name, DefaultParser)
            logger.debug(f"Using parser '{parser_name}' for {channel}")
            return parser_class()
    return DefaultParser()


def _retention_days() -> tuple[int, int] | None:
    cfg = config.get('cleanup') or {}
    try:
        return (
            int(cfg['event_cleanup_days']),
            int(cfg['no_date_cleanup_days']),
        )
    except (KeyError, TypeError, ValueError):
        return None


def _is_expired(
    event_date,
    published_at: datetime,
    now: datetime,
    event_cleanup_days: int,
    no_date_cleanup_days: int,
) -> bool:
    if isinstance(event_date, datetime):
        event_date = event_date.date()
    if isinstance(event_date, date):
        return event_date < now.date() - timedelta(days=event_cleanup_days)
    if event_date is None:
        return published_at < now - timedelta(days=no_date_cleanup_days)
    return False

_SAVED = 'saved'
_SEEN = 'seen'


def _channel_id(message: Message) -> int:
    try:
        return abs(message.peer_id.channel_id)
    except (TelegramError, AttributeError):
        return 0


async def _prefetch_ai(pool, channel: str, parsed, retention, now) -> dict:
    """Запросы к AI по всем постам канала сразу, parsing.concurrency одновременно.

    Возвращает {(message_id, position): результат}, где результат —
      _SAVED                      пост уже в messages: AI не нужен;
      _SEEN                       пост уже оценён AI, текст не менялся (просроченные посты): AI не нужен;
      (дата, категории, ответил)  ответ AI (resolve_full).
    Посты, которым AI не нужен вообще, в словарь не попадают.
    """
    jobs = []
    for message, events, published_at in parsed:
        channel_id = _channel_id(message)
        for event in events:
            if not ai_service.decides_date(channel) and retention is not None and _is_expired(
                event.date, published_at, now, *retention,
            ):
                continue
            if ai_service.needs_ai(event.text, channel, event.position):
                jobs.append((message, event, published_at, channel_id))
    if not jobs:
        return {}

    result: dict = {}
    by_channel: dict[int, list[int]] = {}
    for message, _e, _p, channel_id in jobs:
        by_channel.setdefault(channel_id, []).append(message.id)
    seen: dict[tuple[int, int, int], str] = {}
    for channel_id, ids in by_channel.items():
        for (mid, pos), h in (await load_seen(pool, channel_id, sorted(set(ids)))).items():
            seen[(channel_id, mid, pos)] = h

    todo = []
    for message, event, published_at, channel_id in jobs:
        key = (message.id, event.position)
        try:
            if await _already_saved(pool, channel_id, message.id, event.position):
                result[key] = _SAVED
                continue
        except Exception as e:
            logger.error(f"DB_ERROR | channel={channel} msg_id={message.id} | {e}")
            continue
        if seen.get((channel_id, message.id, event.position)) == text_hash(event.text):
            result[key] = _SEEN
            continue
        todo.append((key, message, event, published_at))

    sem = asyncio.Semaphore(max(1, getattr(ai_service, 'concurrency', 1)))

    async def ask(key, message, event, published_at):
        async with sem:
            result[key] = await ai_service.resolve_full(
                text=event.text, channel=channel, position=event.position,
                published_at=published_at.date(), regex_date=event.date,
                dict_types=categorize(event.text, channel, position=event.position),
            )

    if todo:
        await asyncio.gather(*(ask(*t) for t in todo))
    return result


async def fetch_new_messages(
    client: TelegramClient,
    channel: str,
    pool: asyncpg.Pool,
    bot=None,
    photo_enabled: bool = False,
    limit: int = 100,
) -> int:
    from collector.photo.downloader import download_photo
    from collector.photo.uploader import upload_photo_to_storage

    parser = get_parser_for_channel(channel)
    saved = 0
    skipped_expired = 0
    skipped_seen = 0
    retention = _retention_days()
    if retention is None:
        logger.warning(
            f"RETENTION_UNKNOWN | channel={channel} | "
            "config.cleanup incomplete: expired events are NOT skipped"
        )
    now = datetime.now(timezone.utc)

    try:
        entity = await client.get_entity(channel)
        messages = await client.get_messages(entity, limit=limit)
        logger.info(f"Fetched {len(messages)} messages from {channel}")
    except RPCError as e:
        logger.error(f"Telegram API error fetching {channel}: {e}")
        return 0
    except (ConnectionError, OSError) as e:
        logger.error(f"Network error fetching {channel}: {e}")
        return 0

    await _register_channel(pool, entity)

    # 1) разбор постов; 2) параллельные запросы к AI по тем, кого надо оценить; 3) сохранение
    parsed: list[tuple[Message, list[ParsedEvent], datetime]] = []
    for message in messages:
        if not isinstance(message, Message) or not message.message:
            continue
        try:
            events = parser.parse(message)
        except Exception as e:
            logger.error(
                f"PARSE_ERROR | channel={channel} msg_id={message.id} | {e}"
            )
            continue
        parsed.append((message, events, message.date.replace(tzinfo=timezone.utc)))

    # дайджесты каналов из channels.digest_split режем на события ДО запросов к AI: строки оцениваются как обычные посты
    split_cfg = digest_split.load_config((config.get('channels') or {}).get('digest_split'))
    if split_cfg.applies(channel):
        parsed = await digest_split.apply_digest_split(
            pool, channel, parsed, now, split_cfg, _channel_id,
            parsing_cfg=config.get('parsing') or {}, deduplication_cfg=config.get('deduplication') or {})

    prefetched = await _prefetch_ai(pool, channel, parsed, retention, now)

    for message, events, published_at in parsed:
        for event in events:
            # AI определяет дату → «просрочено?» проверяем после ответа AI, иначе до (дешевле)
            ai_dates = ai_service.decides_date(channel)
            if not ai_dates and retention is not None and _is_expired(
                event.date, published_at, now, *retention,
            ):
                skipped_expired += 1
                continue

            try:
                channel_id = _channel_id(message)
                key = (message.id, event.position)

                event_types = categorize(event.text, channel, position=event.position)

                if ai_service.needs_ai(event.text, channel, event.position):
                    pre = prefetched.get(key)
                    if pre is None:
                        # не попал в предзагрузку (не должно случаться) — спрашиваем здесь
                        if await _already_saved(pool, channel_id, message.id, event.position):
                            continue
                        pre = await ai_service.resolve_full(
                            text=event.text, channel=channel, position=event.position,
                            published_at=published_at.date(), regex_date=event.date,
                            dict_types=event_types,
                        )
                    elif pre == _SAVED:
                        continue              # уже сохранён: платные запросы не повторяем
                    elif pre == _SEEN:
                        skipped_seen += 1     # уже оценён AI раньше (просроченный пост), текст не менялся
                        continue
                    new_date, event_types, answered = pre
                    event = replace(event, date=new_date)
                    if ai_dates and retention is not None and _is_expired(
                        event.date, published_at, now, *retention,
                    ):
                        skipped_expired += 1
                        if answered:
                            await mark_seen(pool, channel_id, message.id, event.position, event.text)
                        continue

                surrogate_id = await _save_event(
                    pool, message, channel, event,
                    channel_id=channel_id,
                    event_types=event_types,
                )

                if surrogate_id is None:
                    continue

                saved += 1

                if (
                    photo_enabled
                    and bot is not None
                    and event.has_photo
                    and len(event.text) <= config['photo']['caption_max_length']
                ):
                    photo_bytes = await download_photo(client, message)
                    if photo_bytes:
                        file_id, storage_msg_id = await upload_photo_to_storage(
                            bot, photo_bytes, message.id
                        )

                        if file_id:
                            await _update_photo(
                                pool=pool,
                                surrogate_id=surrogate_id,
                                photo_file_id=file_id,
                                storage_message_id=storage_msg_id,
                            )

            except Exception as e:
                logger.error(
                    f"DB_ERROR | channel={channel} "
                    f"msg_id={message.id} pos={event.position} | {e}"
                )

    logger.info(
        f"Saved {saved} new events from {channel} "
        f"(skipped_expired={skipped_expired}, skipped_seen={skipped_seen})"
    )
    return saved


async def _register_channel(pool: asyncpg.Pool, entity) -> None:
    """Запоминаем числовой id и @username канала: иерархию дедупликатора задают по имени. Best-effort."""
    try:
        cid = getattr(entity, 'id', None)
        if not isinstance(cid, int) or isinstance(cid, bool):
            return
        username = getattr(entity, 'username', None)
        title = getattr(entity, 'title', None)
        await pool.execute(
            f"INSERT INTO {Tables.CHANNELS} (channel_id, username, title) VALUES ($1, $2, $3) "
            f"ON CONFLICT (channel_id) DO UPDATE SET username = EXCLUDED.username, title = EXCLUDED.title, "
            f"updated_at = now()",
            abs(cid), username if isinstance(username, str) else None, title if isinstance(title, str) else None)
    except Exception as e:
        logger.debug(f"CHANNEL_REGISTER_SKIPPED | {type(e).__name__}: {e}")


async def _already_saved(pool: asyncpg.Pool, channel_id: int, message_id: int, position: int) -> bool:
    row = await pool.fetchval(
        f"SELECT 1 FROM {Tables.MESSAGES} WHERE channel_id = $1 AND id = $2 AND position = $3",
        channel_id, message_id, position,
    )
    return row is not None


async def _save_event(
    pool: asyncpg.Pool,
    message: Message,
    channel: str,
    event: ParsedEvent,
    channel_id: int,
    event_types: list[str] | None = None,
) -> int | None:
    # Возвращает surrogate_id новой строки или None, если событие уже есть.
    # ON CONFLICT без списка колонок: работает и со старым ключом (id, position),
    # и с новым (channel_id, id, position), поэтому код можно выкладывать до миграции.
    published_at = message.date.replace(tzinfo=timezone.utc)

    query = f"""
        INSERT INTO {Tables.MESSAGES} (
            id, position, channel_id, text, entities,
            date, published_at, photo_file_id, storage_message_id,
            event_types
        ) VALUES ($1, $2, $3, $4, $5, $6, $7, $8, $9, $10)
        ON CONFLICT DO NOTHING
        RETURNING surrogate_id
    """

    result = await pool.fetchrow(
        query,
        message.id,
        event.position,
        channel_id,
        event.text,
        json.dumps(event.entities, ensure_ascii=False),
        event.date,
        published_at,
        event.photo_file_id,
        event.storage_message_id,
        normalize_categories(event_types),
    )

    return result['surrogate_id'] if result is not None else None


async def _update_photo(
    pool: asyncpg.Pool,
    surrogate_id: int,
    photo_file_id: str,
    storage_message_id: int | None,
) -> None:
    # По surrogate_id: (id, position) не уникален между каналами.
    await pool.execute(
        f"""
        UPDATE {Tables.MESSAGES}
        SET photo_file_id = $1,
            storage_message_id = $2
        WHERE surrogate_id = $3
        """,
        photo_file_id,
        storage_message_id,
        surrogate_id,
    )
    logger.debug(
        f"PHOTO_SAVED | surrogate_id={surrogate_id} | "
        f"file_id={photo_file_id[:20]}..."
    )
