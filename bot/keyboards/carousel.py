from telegram import InlineKeyboardButton


def carousel_row(index: int, total: int, prev_data: str, next_data: str, next_prefix: str = '') -> list[InlineKeyboardButton]:
    if total <= 1:
        return []
    prev_no = (index - 1) % total + 1
    next_no = (index + 1) % total + 1
    return [
        InlineKeyboardButton(f'◀️ {prev_no}/{total}', callback_data=prev_data),
        InlineKeyboardButton(f'{next_prefix}{next_no}/{total} ▶️', callback_data=next_data),
    ]
