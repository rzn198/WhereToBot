import hashlib

from loguru import logger
from telegram import InlineKeyboardMarkup, InputMediaPhoto, LinkPreviewOptions
from telegram.error import BadRequest, TelegramError

CAPTION_LIMIT = 1024


def _is_not_modified(error: Exception) -> bool:
    return 'message is not modified' in str(error).lower()


def _content_signature(target_type, photo, text, entities, parse_mode, disable_link_preview) -> str:
    """Отпечаток содержимого сообщения без клавиатуры: тип, фото, текст, разметка."""
    raw = repr((
        target_type,
        photo if target_type == 'photo' else None,
        text,
        list(entities) if entities else None,
        parse_mode,
        bool(disable_link_preview),
    ))
    return hashlib.sha1(raw.encode('utf-8')).hexdigest()


async def _delete_stale(context, chat_id: int, message_id: int | None) -> None:
    """Удаляет старое меню-сообщение ПОСЛЕ того, как новое уже отправлено: чат не «схлопывается» и не мигает."""
    if not message_id:
        return
    try:
        await context.bot.delete_message(chat_id=chat_id, message_id=message_id)
        logger.debug(f"MESSENGER_DELETED | msg_id={message_id}")
    except Exception as del_e:
        logger.warning(f"MESSENGER_DELETE_FAIL | {del_e}")


async def edit_or_send(
    context,
    chat_id: int,
    text: str,
    keyboard: InlineKeyboardMarkup,
    photo: str | None = None,
    parse_mode: str = 'Markdown',
    entities=None,
    disable_link_preview: bool = False,
    user_id: int | None = None,
) -> None:
    effective_user_id = user_id or context.user_data.get('user_id')

    use_photo = bool(photo and len(text) <= CAPTION_LIMIT)
    target_type = 'photo' if use_photo else 'text'

    current_type = context.user_data.get('message_type', 'text')
    menu_message_id = context.user_data.get('menu_message_id')

    link_preview = LinkPreviewOptions(is_disabled=True) if disable_link_preview else None

    effective_parse_mode = parse_mode if not entities else None

    signature = _content_signature(
        target_type, photo, text, entities, effective_parse_mode, disable_link_preview,
    )

    # старое сообщение, которое надо убрать после отправки нового (фото ↔ текст редактировать нельзя)
    stale_message_id = None

    if menu_message_id:
        # Содержимое то же, меняются только кнопки («Напомнить» / «Удалить»): правим одну клавиатуру,
        # текст и фото не трогаем — клиент не перерисовывает сообщение.
        same_content = (
            context.user_data.get('menu_content_sig') == signature
            and context.user_data.get('menu_content_msg') == menu_message_id
            and current_type == target_type
        )
        if same_content:
            try:
                logger.debug(f"MESSENGER | markup-only | msg_id={menu_message_id}")
                await context.bot.edit_message_reply_markup(
                    chat_id=chat_id,
                    message_id=menu_message_id,
                    reply_markup=keyboard,
                )
                await _save_session(context, effective_user_id)
                return
            except BadRequest as e:
                if _is_not_modified(e):
                    return
                logger.warning(f"MESSENGER_MARKUP_FAIL | {e} | msg_id={menu_message_id}")
            except TelegramError as e:
                logger.warning(f"MESSENGER_MARKUP_ERROR | {e} | msg_id={menu_message_id}")

        try:
            if target_type == 'photo':
                logger.debug(f"MESSENGER | {current_type}→photo | msg_id={menu_message_id}")
                await context.bot.edit_message_media(
                    chat_id=chat_id,
                    message_id=menu_message_id,
                    media=InputMediaPhoto(
                        media=photo,
                        caption=text,
                        parse_mode=effective_parse_mode,
                        caption_entities=entities,
                    ),
                    reply_markup=keyboard,
                )
                context.user_data['message_type'] = 'photo'
                context.user_data['menu_content_sig'] = signature
                context.user_data['menu_content_msg'] = menu_message_id
                await _save_session(context, effective_user_id)
                return

            elif current_type == 'photo':
                # фото-сообщение нельзя превратить в текстовое: отправим новое, старое удалим после отправки
                logger.debug(f"MESSENGER | photo→text | msg_id={menu_message_id}")
                stale_message_id = menu_message_id

            else:
                logger.debug(f"MESSENGER | text→text | msg_id={menu_message_id}")
                await context.bot.edit_message_text(
                    chat_id=chat_id,
                    message_id=menu_message_id,
                    text=text,
                    entities=entities,
                    reply_markup=keyboard,
                    parse_mode=effective_parse_mode,
                    link_preview_options=link_preview,
                )
                context.user_data['message_type'] = 'text'
                context.user_data['menu_content_sig'] = signature
                context.user_data['menu_content_msg'] = menu_message_id
                await _save_session(context, effective_user_id)
                return

        except BadRequest as e:
            if _is_not_modified(e):
                # Telegram: ни текст, ни кнопки не изменились — сообщение уже в нужном виде
                logger.debug(f"MESSENGER_NOT_MODIFIED | msg_id={menu_message_id}")
                context.user_data['message_type'] = target_type
                context.user_data['menu_content_sig'] = signature
                context.user_data['menu_content_msg'] = menu_message_id
                return
            logger.warning(f"MESSENGER_FAIL | {e} | msg_id={menu_message_id}")
            stale_message_id = menu_message_id

        except TelegramError as e:
            logger.error(f"MESSENGER_ERROR | {e} | msg_id={menu_message_id}")
            context.user_data.pop('menu_message_id', None)
            menu_message_id = None

    if use_photo:
        logger.debug(f"MESSENGER_SEND | type=photo | chat_id={chat_id}")
        try:
            sent = await context.bot.send_photo(
                chat_id=chat_id,
                photo=photo,
                caption=text,
                caption_entities=entities if entities else None,
                reply_markup=keyboard,
                parse_mode=effective_parse_mode,
            )
            context.user_data['message_type'] = 'photo'
        except BadRequest as e:
            logger.warning(f"MESSENGER_PHOTO_INVALID | {e} | photo={photo!r}")
            sent = await context.bot.send_message(
                chat_id=chat_id,
                text=text,
                entities=entities,
                reply_markup=keyboard,
                parse_mode=effective_parse_mode,
                link_preview_options=link_preview,
            )
            context.user_data['message_type'] = 'text'
    else:
        logger.debug(f"MESSENGER_SEND | type=text | chat_id={chat_id}")
        sent = await context.bot.send_message(
            chat_id=chat_id,
            text=text,
            entities=entities,
            reply_markup=keyboard,
            parse_mode=effective_parse_mode,
            link_preview_options=link_preview,
        )
        context.user_data['message_type'] = 'text'

    context.user_data['menu_message_id'] = sent.message_id
    context.user_data['menu_content_sig'] = (
        signature if context.user_data['message_type'] == target_type else None
    )
    context.user_data['menu_content_msg'] = sent.message_id
    logger.debug(f"MESSENGER_SENT | type={context.user_data['message_type']} | new_msg_id={sent.message_id}")
    await _save_session(context, effective_user_id)
    await _delete_stale(context, chat_id, stale_message_id)


async def _save_session(context, user_id: int | None) -> None:
    if not user_id:
        return
    from bot.middleware.session import save_session
    await save_session(context, user_id)
