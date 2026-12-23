"""Правило даты для постов-афиш на период в промпте ИИ: первый день периода, но не раньше публикации."""
from datetime import date

from collector.ai import extractor


def _prompt() -> str:
    return extractor.build_user_prompt("Афиша недели 14 — 20 декабря", date(2026, 12, 14), ["Концерты"], 2000)


def test_period_with_start_uses_first_day_not_before_publication():
    p = _prompt()
    assert "ПЕРВЫЙ день периода" in p
    assert "не раньше даты публикации" in p
    assert "период уже идёт — дата публикации" in p


def test_period_with_only_end_keeps_last_day():
    p = _prompt()
    assert "назван только конец" in p and "«выставка до 20 ноября»" in p


def test_old_last_day_rule_removed():
    assert "— последний день периода. " not in _prompt()


def test_period_start_in_the_past_still_accepted_by_validator():
    # ИИ поставил начало периода, который уже идёт: 14 декабря при публикации 16-го — в пределах допустимого окна года
    r = extractor.parse_response('{"date": "2026-12-14", "categories": []}', ["Концерты"], date(2026, 12, 16))
    assert r.date == date(2026, 12, 14)
