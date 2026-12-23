"""Журнал использования ИИ: одна JSON-строка на прогон процесса (logs/ai_usage.jsonl).

Пишет коллектор (парсинг постов, разрезание дайджестов) и алерты ИИ-парсинга; читает ежедневная сводка админу в боте.
Контейнеры делят том logs, поэтому файл — самый простой канал между ними. Записи старше `KEEP_DAYS` вычищаются при записи.
Любая ошибка записи или чтения только в лог: на работу сервисов журнал влиять не должен.
"""
from __future__ import annotations

import json
from collections import defaultdict
from datetime import datetime, timedelta, timezone
from pathlib import Path

from loguru import logger

KEEP_DAYS = 14
PRUNE_AT_BYTES = 512 * 1024
_NUM = ('calls', 'ok', 'model_errors', 'bad_outputs', 'tokens_in', 'tokens_out',
        'resolved', 'fallback', 'items', 'digests', 'fallbacks')


def _path() -> Path:
    from shared.logging import LOGS_DIR
    return Path(LOGS_DIR) / 'ai_usage.jsonl'


def client_fields(client) -> dict:
    """Счётчики клиента ИИ за прогон + признаки отказа."""
    if client is None:
        return {}
    st = client.stats
    return {
        'calls': st.calls, 'ok': st.ok, 'model_errors': st.model_errors, 'bad_outputs': st.bad_outputs,
        'tokens_in': st.prompt_tokens, 'tokens_out': st.completion_tokens,
        'auth_failed': bool(getattr(client, 'auth_failed', False)),
        'exhausted': bool(getattr(client, 'exhausted', False)),
        'models': dict(st.by_model),
    }


def append(rec: dict, path: Path | None = None, now: datetime | None = None) -> None:
    try:
        p = path or _path()
        p.parent.mkdir(parents=True, exist_ok=True)
        rec = {'ts': (now or datetime.now(timezone.utc)).isoformat(timespec='seconds'), **rec}
        with p.open('a', encoding='utf-8') as f:
            f.write(json.dumps(rec, ensure_ascii=False) + '\n')
        if p.stat().st_size > PRUNE_AT_BYTES:
            _prune(p, now or datetime.now(timezone.utc))
    except Exception as e:
        logger.warning(f"AI_USAGE_WRITE_ERROR | {type(e).__name__}: {e}")


def _prune(p: Path, now: datetime) -> None:
    cutoff = now - timedelta(days=KEEP_DAYS)
    keep = [r for r in _read_file(p) if _ts(r) and _ts(r) >= cutoff]
    tmp = p.with_suffix('.tmp')
    tmp.write_text(''.join(json.dumps(r, ensure_ascii=False) + '\n' for r in keep), encoding='utf-8')
    tmp.replace(p)


def _ts(rec: dict) -> datetime | None:
    try:
        return datetime.fromisoformat(rec['ts'])
    except (KeyError, ValueError, TypeError):
        return None


def _read_file(p: Path) -> list[dict]:
    out = []
    try:
        with p.open(encoding='utf-8') as f:
            for line in f:
                try:
                    r = json.loads(line)
                except ValueError:
                    continue
                if isinstance(r, dict):
                    out.append(r)
    except FileNotFoundError:
        pass
    return out


def read_since(since: datetime, path: Path | None = None) -> list[dict]:
    try:
        return [r for r in _read_file(path or _path()) if (t := _ts(r)) and t >= since]
    except Exception as e:
        logger.warning(f"AI_USAGE_READ_ERROR | {type(e).__name__}: {e}")
        return []


def summarize(records: list[dict]) -> dict[str, dict]:
    """По процессам: сумма числовых полей, число прогонов (runs), наличие отказа ключа/моделей."""
    out: dict[str, dict] = defaultdict(lambda: {'runs': 0, 'auth_failed': False, 'exhausted': False,
                                                **{k: 0 for k in _NUM}})
    for r in records:
        proc = r.get('process')
        if not proc or proc == 'alert':
            continue
        s = out[proc]
        s['runs'] += 1
        for k in _NUM:
            try:
                s[k] += int(r.get(k) or 0)
            except (TypeError, ValueError):
                pass
        s['auth_failed'] = s['auth_failed'] or bool(r.get('auth_failed'))
        s['exhausted'] = s['exhausted'] or bool(r.get('exhausted'))
    return dict(out)


def alerts(records: list[dict]) -> list[dict]:
    return [r for r in records if r.get('process') == 'alert']
