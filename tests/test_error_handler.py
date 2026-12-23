import asyncio
from types import SimpleNamespace

import pytest
from telegram import Update
from telegram.error import BadRequest, Forbidden, NetworkError, TimedOut

from bot.handlers import errors as eh
from shared.config import config


def test_harmless():
    assert eh.is_harmless(BadRequest("Message is not modified: specified new message content..."))
    assert eh.is_harmless(BadRequest("Query is too old and response timeout expired"))
    assert eh.is_harmless(Forbidden("bot was blocked by the user"))
    assert eh.is_harmless(TimedOut())
    assert eh.is_harmless(NetworkError("x"))
    assert not eh.is_harmless(BadRequest("Can't parse entities"))
    assert not eh.is_harmless(ValueError("boom"))
    assert not eh.is_harmless(None)


def _raise_in_project():
    raise ValueError("boom " + "x" * 500)


def test_location_and_alert_text():
    try:
        _raise_in_project()
    except ValueError as e:
        err = e
    loc = eh.error_location(err)
    assert 'test_error_handler.py' in loc and '_raise_in_project' in loc
    text = eh.build_alert(err, None, suppressed=3)
    assert text.startswith('🔴 Ошибка в боте: ValueError') and 'Ещё 3 раз' in text and len(text) < 700


def test_throttle():
    t = eh.AlertThrottle()
    assert t.check('a', 3600, now=0) == (True, 0)
    assert t.check('a', 3600, now=10) == (False, 0)
    assert t.check('a', 3600, now=20) == (False, 0)
    assert t.check('b', 3600, now=20) == (True, 0)
    assert t.check('a', 3600, now=4000) == (True, 2)
    assert t.check('a', 3600, now=4001) == (False, 0)


def _upd(data='nav:expand'):
    answered = []

    async def answer(*a, **k):
        answered.append(1)
    q = SimpleNamespace(data=data, answer=answer)
    from unittest.mock import MagicMock
    upd = MagicMock(spec=Update)
    upd.callback_query, upd.message, upd.effective_user = q, None, SimpleNamespace(id=42)
    return upd, answered


def _ctx(err):
    sent = []

    async def send_message(**kw):
        sent.append(kw)
    return SimpleNamespace(error=err, bot=SimpleNamespace(send_message=send_message)), sent


@pytest.fixture(autouse=True)
def prod(monkeypatch):
    monkeypatch.setitem(config, 'env', 'production')
    monkeypatch.setitem(config, 'telegram', {'admin_user_id': 7})
    monkeypatch.setattr(eh, 'throttle', eh.AlertThrottle())
    monkeypatch.setattr(eh, 'describe_update', lambda u: 'кнопка «nav:expand», user 42')


def test_handler_alerts_once_and_answers_callback():
    upd, answered = _upd()
    ctx, sent = _ctx(ValueError("boom"))
    asyncio.run(eh.handle_error(upd, ctx))
    asyncio.run(eh.handle_error(upd, ctx))
    assert len(sent) == 1 and sent[0]['chat_id'] == 7 and 'ValueError: boom' in sent[0]['text']
    assert answered == [1, 1]


def test_handler_ignores_harmless():
    upd, _ = _upd()
    ctx, sent = _ctx(BadRequest("Message is not modified"))
    asyncio.run(eh.handle_error(upd, ctx))
    assert sent == []


def test_handler_survives_send_failure(monkeypatch):
    upd, _ = _upd()
    ctx, _ = _ctx(ValueError("boom"))

    async def bad(**kw):
        raise RuntimeError('tg down')
    ctx.bot.send_message = bad
    asyncio.run(eh.handle_error(upd, ctx))                          # не бросает


def test_disabled_and_local(monkeypatch):
    upd, _ = _upd()
    ctx, sent = _ctx(ValueError("boom"))
    monkeypatch.setitem(config, 'error_alerts', {'enabled': False})
    asyncio.run(eh.handle_error(upd, ctx))
    assert sent == []
    monkeypatch.setitem(config, 'error_alerts', {'enabled': True})
    monkeypatch.setitem(config, 'env', 'local')
    asyncio.run(eh.handle_error(upd, ctx))
    assert sent == []


def test_expand_after_restart_keeps_card():
    from bot.handlers import navigation
    calls = []

    async def answer(text=None, show_alert=False):
        calls.append((text, show_alert))
    q = SimpleNamespace(data='nav:expand', answer=answer)
    upd = SimpleNamespace(callback_query=q, effective_user=SimpleNamespace(id=1))
    ctx = SimpleNamespace(user_data={}, bot_data={'pool': None})
    asyncio.run(navigation.handle_navigation(upd, ctx))
    assert calls == [('Сессия истекла. Выбери фильтр заново.', True)]
    assert 'expanded' not in ctx.user_data
