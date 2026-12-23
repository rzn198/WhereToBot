import asyncio
import json
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

from bot.notifications import daily_summary as ds
from shared import ai_health, ai_usage

S = ai_health.load_settings(None)
NOW = datetime(2026, 12, 23, 8, 0, tzinfo=timezone.utc)


def rec(**kw):
    return {'process': 'parsing', 'resolved': 40, 'fallback': 0, 'calls': 40, 'bad_outputs': 0, **kw}


# ---------- оценка и алерты

def test_evaluate_ok_and_nodata():
    assert ai_health.evaluate(rec(), S)[0] == 'ok'
    assert ai_health.evaluate(rec(resolved=0, fallback=0, calls=0), S)[0] == 'nodata'
    assert ai_health.evaluate(rec(resolved=5, fallback=10, calls=5), S)[0] == 'ok'     # мало данных для порогов


def test_evaluate_critical_and_bad():
    assert ai_health.evaluate(rec(auth_failed=True), S)[0] == 'critical'
    assert ai_health.evaluate(rec(exhausted=True), S)[0] == 'critical'
    st, why = ai_health.evaluate(rec(resolved=20, fallback=20), S)
    assert st == 'bad' and '20 из 40' in why
    assert ai_health.evaluate(rec(bad_outputs=15), S)[0] == 'bad'


def test_critical_alerts_immediately_then_reminder_then_recovery():
    m = ai_health.AIHealthMonitor()
    out = m.process('X', rec(auth_failed=True), S, now=0)
    assert len(out) == 1 and out[0].startswith('🔴')
    assert m.process('X', rec(auth_failed=True), S, now=3600) == []                   # без спама
    assert 'всё ещё' in m.process('X', rec(auth_failed=True), S, now=25 * 3600)[0]
    assert m.process('X', rec(), S, now=26 * 3600)[0].startswith('🟢')
    assert m.process('X', rec(), S, now=27 * 3600) == []


def test_threshold_needs_two_runs_in_a_row():
    m = ai_health.AIHealthMonitor()
    bad = rec(resolved=10, fallback=30)
    assert m.process('X', bad, S, now=0) == []
    assert m.process('X', rec(), S, now=1) == []                                      # серия сброшена
    assert m.process('X', bad, S, now=2) == []
    assert len(m.process('X', bad, S, now=3)) == 1


def test_nodata_keeps_state():
    m = ai_health.AIHealthMonitor()
    m.process('X', rec(auth_failed=True), S, now=0)
    assert m.process('X', rec(resolved=0, fallback=0, calls=0), S, now=1) == []
    assert m.process('X', rec(), S, now=2)[0].startswith('🟢')


def test_settings_bad_values_fall_back():
    s = ai_health.load_settings({'min_calls': 'abc', 'consecutive_runs': 0, 'enabled': False})
    assert s['min_calls'] == 20 and s['consecutive_runs'] == 1 and s['enabled'] is False


# ---------- журнал

def test_usage_roundtrip_and_prune(tmp_path):
    p = tmp_path / 'u.jsonl'
    old = NOW - timedelta(days=30)
    ai_usage.append({'process': 'parsing', 'resolved': 1}, p, now=old)
    ai_usage.append({'process': 'parsing', 'resolved': 5, 'fallback': 1, 'calls': 6, 'tokens_in': 100}, p, now=NOW)
    ai_usage.append({'process': 'digest_split', 'digests': 2, 'items': 20}, p, now=NOW)
    ai_usage.append({'process': 'alert', 'text': 'x'}, p, now=NOW)
    recs = ai_usage.read_since(NOW - timedelta(hours=24), p)
    assert len(recs) == 3
    s = ai_usage.summarize(recs)
    assert s['parsing']['resolved'] == 5 and s['digest_split']['items'] == 20 and 'alert' not in s
    assert len(ai_usage.alerts(recs)) == 1
    ai_usage._prune(p, NOW)
    assert len(ai_usage._read_file(p)) == 3


def test_usage_read_missing_and_garbage(tmp_path):
    assert ai_usage.read_since(NOW, tmp_path / 'none.jsonl') == []
    p = tmp_path / 'g.jsonl'
    p.write_text('мусор\n{"process":"parsing","ts":"%s","resolved":2}\n' % NOW.isoformat(), encoding='utf-8')
    assert ai_usage.summarize(ai_usage.read_since(NOW - timedelta(hours=1), p))['parsing']['resolved'] == 2


# ---------- логи ошибок

def _log(tmp_path, lines):
    (tmp_path / 'collector_errors.log').write_text('\n'.join(lines) + '\n', encoding='utf-8')


def test_scan_error_logs(tmp_path):
    fmt = "{} | {:<8} | mod | upd:- | {}"
    _log(tmp_path, [
        fmt.format('2026-12-23 07:00:00', 'ERROR', 'PARSE_ERROR | channel=1 msg_id=55 | boom'),
        'Traceback (most recent call last):',
        fmt.format('2026-12-23 07:10:00', 'ERROR', 'PARSE_ERROR | channel=2 msg_id=56 | boom'),
        fmt.format('2026-12-23 07:20:00', 'WARNING', 'AI_PARSING_UNAVAILABLE | нет ключа'),
        fmt.format('2026-12-20 07:00:00', 'ERROR', 'OLD | давно'),
    ])
    res = ds.scan_error_logs(tmp_path, NOW - timedelta(hours=24))
    st = res['collector']
    assert st['errors'] == 2 and st['warnings'] == 1
    assert st['top'].most_common(1)[0] == ('PARSE_ERROR', 2)


def test_errors_section_clean(tmp_path):
    assert 'нет' in ds._errors(NOW, tmp_path)


# ---------- сводка целиком (БД подменена)

class Row(dict):
    def __getitem__(self, k):
        return dict.__getitem__(self, k)


class FakePool:
    def __init__(self, fail_on=None):
        self.fail_on = fail_on

    async def fetch(self, sql, *a):
        if self.fail_on and self.fail_on in sql:
            raise RuntimeError('db down')
        if 'collector_runs' in sql:
            return [Row(service='collector', status='ok', started_at=NOW - timedelta(hours=3),
                        finished_at=NOW - timedelta(hours=3), heartbeat_at=NOW - timedelta(hours=3)),
                    Row(service='event_collector', status='ok', started_at=NOW - timedelta(hours=30),
                        finished_at=NOW - timedelta(hours=30), heartbeat_at=NOW - timedelta(hours=30))]
        if 'push_log' in sql:
            return [Row(push_date=NOW.date(), status='sent', n=30), Row(push_date=NOW.date(), status='blocked', n=1)]
        if 'FROM messages' in sql:
            return [Row(name='@a', d1=5, w=20), Row(name='@dead', d1=0, w=3)]
        return [Row(name='polako', d1=7, w=40)]

    async def fetchrow(self, sql, *a):
        if 'dedup_runs' in sql:
            return Row(runs=2, req=14, tin=12000, tout=900, hid=12, unh=1, err=0)
        return Row(active=41, new=3, total=520)

    async def fetchval(self, sql, *a):
        return 35


def test_build_summary(tmp_path):
    up = tmp_path / 'u.jsonl'
    ai_usage.append({'process': 'parsing', 'resolved': 57, 'fallback': 2, 'calls': 61, 'bad_outputs': 1,
                     'tokens_in': 120000, 'tokens_out': 8000}, up, now=NOW - timedelta(hours=2))
    ai_usage.append({'process': 'alert', 'text': '🔴 ИИ-парсинг постов: тест'}, up, now=NOW - timedelta(hours=1))
    text = asyncio.run(ds.build_summary(FakePool(), NOW, logs_dir=tmp_path, usage_path=up))
    assert 'Как дела' in text and 'Ср, 23 декабря, 09:00' in text
    assert '@dead' in text                                    # молчащий канал
    assert 'event_collector: ok, 30 ч назад' in text and '⚠️ event_collector' in text
    assert 'оценено 57' in text and '120.0k' in text
    assert 'тест' in text and 'отправлено 30' in text and 'Активных за сутки 41' in text
    assert len(text) <= ds.MAX_LEN


def test_section_failure_does_not_break_summary(tmp_path):
    text = asyncio.run(ds.build_summary(FakePool(fail_on='collector_runs'), NOW, logs_dir=tmp_path,
                                        usage_path=tmp_path / 'u.jsonl'))
    assert 'Раздел «сервисы» не собрался' in text and 'Пользователи' in text


def test_summary_settings():
    assert ds.load_settings({'mode': True, 'time': '07:30'}) == {'mode': 'on', 'hour': 7, 'minute': 30}
    assert ds.load_settings({'mode': False})['mode'] == 'off'
    assert ds.load_settings({'time': '99:99'})['hour'] == 9


def test_service_reports_usage_and_alerts(tmp_path, monkeypatch):
    """end_run коллектора: запись в журнал и алерт админу при отвергнутом ключе."""
    from types import SimpleNamespace
    from collector.ai.service import AIParsingService
    from shared import ai_usage as au
    from shared.config import config

    path = tmp_path / 'u.jsonl'
    monkeypatch.setattr(au, '_path', lambda: path)
    monkeypatch.setitem(config, 'env', 'production')
    monkeypatch.setattr(ai_health, 'monitor', ai_health.AIHealthMonitor())
    sent = []

    async def fake_send(text):
        sent.append(text)
        return True
    monkeypatch.setattr('deduplicator.notify.send_admin', fake_send)

    svc = AIParsingService(cfg={'date_method': 'ai'}, client=SimpleNamespace(
        stats=SimpleNamespace(calls=3, ok=0, model_errors=1, bad_outputs=0, prompt_tokens=0, completion_tokens=0,
                              by_model={}, line=lambda: 'x'),
        models=['m'], api_key='k', auth_failed=True, exhausted=False, begin_run=lambda: None, aclose=lambda: asyncio.sleep(0)))
    svc._init()
    svc.counters.update(fallback=3)
    asyncio.run(svc.end_run())
    recs = au._read_file(path)
    assert [r['process'] for r in recs] == ['parsing', 'alert']
    assert len(sent) == 1 and 'ключ отвергнут' in sent[0]
