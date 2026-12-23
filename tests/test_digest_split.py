import asyncio
import json
from datetime import date, datetime, timedelta, timezone
from types import SimpleNamespace

import pytest

from collector import digest_split as ds
from collector.parsers.base import ParsedEvent
from shared.ai import AIUnavailable

PUB = date(2026, 12, 20)
NOW = datetime(2026, 12, 20, 12, 0, tzinfo=timezone.utc)
TEXT = (
    "Афиша недели 21 — 27 декабря\n\n"
    "Понедельник, 21 декабря\n"
    "Квиз в баре Alibi, 20:00\n"
    "Вторник, 22 декабря\n"
    "Концерт Dubioza, Dom omladine, 21:00 https://example.com/dub\n"
)
LINE1 = "Квиз в баре Alibi, 20:00"
LINE2 = "Концерт Dubioza, Dom omladine, 21:00 https://example.com/dub"


def _resp(*pairs):
    return json.dumps({"items": [{"line": l, "date": d} for l, d in pairs]}, ensure_ascii=False)


def test_parse_ok_and_offsets():
    items, bad = ds.parse_response(_resp((LINE1, "2026-12-21"), (LINE2, "2026-12-22")), TEXT, PUB)
    assert bad == 0 and len(items) == 2
    assert TEXT[items[0].start:items[0].end] == LINE1
    assert items[1].date == date(2026, 12, 22)


def test_parse_accepts_code_fence():
    items, _ = ds.parse_response("```json\n" + _resp((LINE1, None), (LINE2, None)) + "\n```", TEXT, PUB)
    assert [i.date for i in items] == [None, None]


@pytest.mark.parametrize("raw", [
    "не json",
    '{"items": "x"}',
    _resp((LINE1, None)),                                    # одна строка
    _resp((LINE1, None), ("Выдуманная строка про концерт", None)),   # не дословно
    _resp((LINE2, None), (LINE1, None)),                     # не по порядку
    _resp((LINE1, None), ("Квиз", None)),                    # слишком короткая
])
def test_parse_rejects(raw):
    with pytest.raises(ds.BadSplit):
        ds.parse_response(raw, TEXT, PUB)


def test_parse_too_many():
    with pytest.raises(ds.BadSplit):
        ds.parse_response(_resp((LINE1, None), (LINE2, None)), TEXT, PUB, max_items=1)


def test_dates_out_of_range_become_none():
    items, bad = ds.parse_response(
        _resp((LINE1, "2020-01-01"), (LINE2, "мусор")), TEXT, PUB)
    assert bad == 2 and [i.date for i in items] == [None, None]
    items, bad = ds.parse_response(_resp((LINE1, "2026-12-19"), (LINE2, "2029-01-01")), TEXT, PUB)
    assert items[0].date == date(2026, 12, 19) and items[1].date is None and bad == 1


def test_to_events_recalculates_entities():
    start = TEXT.index(LINE2)
    url = "https://example.com/dub"
    off = len(TEXT[:TEXT.index(url)].encode("utf-16-le")) // 2
    ents = [{"type": "url", "offset": off, "length": len(url)}]
    items, _ = ds.parse_response(_resp((LINE1, None), (LINE2, None)), TEXT, PUB)
    evs = ds.to_events(items, TEXT, ents)
    assert [e.position for e in evs] == [1, 2]
    assert evs[0].text == LINE1 and not evs[0].entities
    assert evs[1].text == LINE2
    assert len(evs[1].entities) == 1
    e = evs[1].entities[0]
    e = e if isinstance(e, dict) else vars(e)
    assert e["offset"] == LINE2.index(url) and start > 0


def test_config():
    assert ds.load_config(None).mode == 'off'
    assert ds.load_config({'mode': 'bogus'}).mode == 'off'
    c = ds.load_config({'mode': 'shadow', 'channels': ['@Sta_Imas_Beograd']})
    assert c.applies('@sta_imas_beograd') and not c.applies('@other')
    assert not ds.load_config({'mode': 'off', 'channels': ['@a']}).applies('@a')


# ---- интеграция с подменой БД и ИИ

class FakePool:
    def __init__(self, positions=()):
        self.positions = positions

    async def fetch(self, sql, *args):
        return [{'position': p} for p in self.positions]


class FakeClient:
    available = True

    def __init__(self, answer=None, exc=None):
        self.answer, self.exc, self.calls = answer, exc, 0

    async def complete(self, system, user):
        self.calls += 1
        if self.exc:
            raise self.exc
        return self.answer

    def report_ok(self): pass
    def report_bad_output(self): pass


LIST_CFG = {'ai': {'list_markers': {'strong': ['афиша недели']}}}
_next = [1000]


def _msg():
    _next[0] += 1
    return SimpleNamespace(id=_next[0])


def _run(mode, pool=None, client=None, text=TEXT, published=None, tmp=None):
    msg = _msg()
    ev = ParsedEvent(text=text, entities=[], date=None, position=0)
    cfg = ds.load_config({'mode': mode, 'channels': ['@c']})
    published = published or NOW
    out = asyncio.run(ds.apply_digest_split(
        pool or FakePool(), '@c', [(msg, [ev], published)], NOW, cfg, lambda m: 7, client=client,
        deduplication_cfg=LIST_CFG, audit_path=tmp / 'a.jsonl'))
    return msg, out[0][1], out[0], (tmp / 'a.jsonl')


GOOD = _resp((LINE1, "2026-12-21"), (LINE2, "2026-12-22"))


def test_mode_off_and_unlisted_channel(tmp_path):
    cl = FakeClient(GOOD)
    _, evs, _, _ = _run('off', client=cl, tmp=tmp_path)
    assert cl.calls == 0 and len(evs) == 1
    cfg = ds.load_config({'mode': 'on', 'channels': ['@other']})
    out = asyncio.run(ds.apply_digest_split(FakePool(), '@c', [('m', ['e'], NOW)], NOW, cfg, lambda m: 1))
    assert out == [('m', ['e'], NOW)]


def test_shadow_keeps_original_and_writes_audit(tmp_path):
    cl = FakeClient(GOOD)
    _, evs, _, audit = _run('shadow', client=cl, tmp=tmp_path)
    assert cl.calls == 1 and len(evs) == 1 and evs[0].position == 0
    rec = json.loads(audit.read_text(encoding='utf-8').splitlines()[0])
    assert rec['ok'] and rec['items'] == 2 and rec['lines'][0]['date'] == '2026-12-21'


def test_on_replaces_digest_with_lines(tmp_path):
    _, evs, _, _ = _run('on', client=FakeClient(GOOD), tmp=tmp_path)
    assert [e.position for e in evs] == [1, 2]
    assert [e.date for e in evs] == [date(2026, 12, 21), date(2026, 12, 22)]


@pytest.mark.parametrize("client", [
    FakeClient(exc=AIUnavailable("down")),
    FakeClient("мусор"),
    FakeClient(_resp((LINE1, None))),
])
def test_on_falls_back_to_whole_post(tmp_path, client):
    _, evs, _, audit = _run('on', client=client, tmp=tmp_path)
    assert len(evs) == 1 and evs[0].position == 0 and evs[0].text == TEXT
    assert json.loads(audit.read_text(encoding='utf-8').splitlines()[0])['ok'] is False


def test_not_a_digest_no_call(tmp_path):
    cl = FakeClient(GOOD)
    _, evs, _, _ = _run('on', client=cl, text="Просто пост про один концерт в клубе, приходите", tmp=tmp_path)
    assert cl.calls == 0 and len(evs) == 1


def test_old_post_not_split(tmp_path):
    cl = FakeClient(GOOD)
    _run('on', client=cl, published=NOW - timedelta(days=30), tmp=tmp_path)
    assert cl.calls == 0


def test_existing_whole_digest_stays(tmp_path):
    cl = FakeClient(GOOD)
    _, evs, _, _ = _run('on', pool=FakePool([0]), client=cl, tmp=tmp_path)
    assert cl.calls == 0 and len(evs) == 1 and evs[0].position == 0


def test_already_split_drops_whole_post(tmp_path):
    cl = FakeClient(GOOD)
    _, evs, _, _ = _run('on', pool=FakePool([1, 2]), client=cl, tmp=tmp_path)
    assert cl.calls == 0 and evs == []


def test_too_long_text_not_split(tmp_path):
    cl = FakeClient(GOOD)
    _run('on', client=cl, text=TEXT + "я" * 9000, tmp=tmp_path)
    assert cl.calls == 0


def test_one_attempt_per_post(tmp_path):
    cl = FakeClient("мусор")
    msg = _msg()
    ev = ParsedEvent(text=TEXT, entities=[], date=None, position=0)
    cfg = ds.load_config({'mode': 'on', 'channels': ['@c']})
    for _ in range(3):
        asyncio.run(ds.apply_digest_split(FakePool(), '@c', [(msg, [ev], NOW)], NOW, cfg, lambda m: 7,
                                          client=cl, deduplication_cfg=LIST_CFG, audit_path=tmp_path / 'a'))
    assert cl.calls == 1


def test_no_duplicate_whole_post_after_successful_split_same_process(tmp_path):
    """Успешная нарезка в on → в БД строки 1..2 → повторный прогон в том же процессе не должен вернуть цельный пост."""
    cl = FakeClient(GOOD)
    msg = _msg()
    ev = ParsedEvent(text=TEXT, entities=[], date=None, position=0)
    cfg = ds.load_config({'mode': 'on', 'channels': ['@c']})
    kw = dict(client=cl, deduplication_cfg=LIST_CFG, audit_path=tmp_path / 'a')
    first = asyncio.run(ds.apply_digest_split(FakePool(), '@c', [(msg, [ev], NOW)], NOW, cfg, lambda m: 7, **kw))
    assert [e.position for e in first[0][1]] == [1, 2]
    second = asyncio.run(ds.apply_digest_split(FakePool([1, 2]), '@c', [(msg, [ev], NOW)], NOW, cfg, lambda m: 7, **kw))
    assert second[0][1] == [] and cl.calls == 1


def test_shadow_one_request_per_post_per_process(tmp_path):
    cl = FakeClient(GOOD)
    msg = _msg()
    ev = ParsedEvent(text=TEXT, entities=[], date=None, position=0)
    cfg = ds.load_config({'mode': 'shadow', 'channels': ['@c']})
    for _ in range(3):
        asyncio.run(ds.apply_digest_split(FakePool(), '@c', [(msg, [ev], NOW)], NOW, cfg, lambda m: 7,
                                          client=cl, deduplication_cfg=LIST_CFG, audit_path=tmp_path / 'a'))
    assert cl.calls == 1
