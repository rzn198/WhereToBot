"""Алерты админу на сбои ИИ-парсинга постов (#61).

Оценивается каждый прогон коллектора (record из shared.ai_usage):
  critical  ключ отвергнут (401/403) или все модели исчерпаны — алерт сразу;
  bad       при `min_calls`+ оценённых постов доля откатов на regex/словарь выше `fallback_share`
            или доля битых ответов выше `bad_output_share` — алерт после `consecutive_runs` плохих прогонов подряд;
  nodata    ИИ в прогоне не нужен (нечего оценивать) — состояние не меняется.
Схема как у event_collector.health: сообщение при переходе в «плохо», напоминание раз в `remind_hours`,
«🟢 восстановился» при возврате. Состояние хранится в памяти процесса (после рестарта эпизод начинается заново).
"""
from __future__ import annotations

import time
from dataclasses import dataclass

from loguru import logger

DEFAULTS = {
    'enabled': True,
    'min_calls': 20,
    'fallback_share': 0.30,
    'bad_output_share': 0.25,
    'consecutive_runs': 2,
    'remind_hours': 24.0,
}


def load_settings(raw: dict | None) -> dict:
    raw = raw or {}
    out = dict(DEFAULTS)
    for k, default in DEFAULTS.items():
        if k not in raw:
            continue
        try:
            out[k] = bool(raw[k]) if isinstance(default, bool) else type(default)(raw[k])
        except (TypeError, ValueError):
            logger.warning(f"AI_ALERTS_BAD_SETTING | {k}={raw[k]!r} → {default}")
    out['consecutive_runs'] = max(1, int(out['consecutive_runs']))
    return out


def evaluate(rec: dict, s: dict) -> tuple[str, str]:
    """('ok'|'bad'|'critical'|'nodata', причина)."""
    if rec.get('auth_failed'):
        return 'critical', "ключ отвергнут (401/403): посты разбираются regex и словарём. Проверь OPENCODE_PARSING_API_KEY"
    if rec.get('exhausted'):
        return 'critical', "все модели из цепочки отказали: посты разбираются regex и словарём"
    resolved, fallback = int(rec.get('resolved') or 0), int(rec.get('fallback') or 0)
    total = resolved + fallback
    if total == 0:
        return 'nodata', ''
    if total < s['min_calls']:
        return 'ok', ''
    reasons = []
    if fallback / total > s['fallback_share']:
        reasons.append(f"{fallback} из {total} постов ушли на запасную логику ({fallback / total:.0%})")
    calls = int(rec.get('calls') or 0)
    bad = int(rec.get('bad_outputs') or 0)
    if calls and bad / calls > s['bad_output_share']:
        reasons.append(f"битых ответов модели {bad} из {calls} ({bad / calls:.0%})")
    return ('bad', '; '.join(reasons)) if reasons else ('ok', '')


@dataclass
class _State:
    status: str = 'ok'
    bad_streak: int = 0
    last_alert: float = 0.0


class AIHealthMonitor:

    def __init__(self):
        self._st: dict[str, _State] = {}

    def process(self, name: str, rec: dict, settings: dict, now: float | None = None) -> list[str]:
        now = time.time() if now is None else now
        status, reason = evaluate(rec, settings)
        st = self._st.setdefault(name, _State())
        logger.info(f"AI_HEALTH | {name} | status={status}" + (f" | {reason}" if reason else ""))
        if status == 'nodata':
            return []
        msgs: list[str] = []
        if status == 'ok':
            if st.status == 'broken':
                msgs.append(f"🟢 {name}: ИИ работает штатно")
            st.status, st.bad_streak = 'ok', 0
            return msgs
        st.bad_streak = st.bad_streak + 1 if status == 'bad' else max(st.bad_streak, settings['consecutive_runs'])
        if st.bad_streak < settings['consecutive_runs']:
            return []                     # первый плохой прогон из нескольких обязательных — ждём подтверждения
        if st.status != 'broken':
            msgs.append(f"🔴 {name}: {reason}")
            st.last_alert = now
        elif now - st.last_alert >= settings['remind_hours'] * 3600:
            msgs.append(f"🔴 {name}: всё ещё плохо — {reason}")
            st.last_alert = now
        st.status = 'broken'
        return msgs


monitor = AIHealthMonitor()
