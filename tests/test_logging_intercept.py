"""Стандартный logging (PTB, httpx, Telethon) попадает в loguru; UNPARSED пишется один раз на текст."""
import logging

from loguru import logger

from collector.date_parser import parser as dp
from shared.logging import InterceptHandler


def _capture():
    msgs = []
    sink_id = logger.add(lambda m: msgs.append(m.record), level="DEBUG", format="{message}")
    return msgs, sink_id


def test_stdlib_warning_goes_to_loguru_with_traceback():
    msgs, sid = _capture()
    lg = logging.getLogger("telegram.ext.Updater.test")
    lg.handlers[:] = [InterceptHandler()]
    lg.propagate = False
    lg.setLevel(logging.WARNING)
    try:
        try:
            raise ConnectionError("boom {x}")
        except ConnectionError:
            lg.error("Exception happening while polling {not_a_placeholder}", exc_info=True)
        lg.info("не должно попасть")
    finally:
        logger.remove(sid)
    assert len(msgs) == 1
    r = msgs[0]
    assert r["level"].name == "ERROR" and "polling {not_a_placeholder}" in r["message"]
    assert r["exception"] is not None and r["exception"].type is ConnectionError


def test_unparsed_logged_once_per_text():
    dp._UNPARSED_SEEN.clear()
    msgs, sid = _capture()
    try:
        for _ in range(3):
            dp._log_unparsed("Просто текст без даты")
        dp._log_unparsed("Другой текст без даты")
    finally:
        logger.remove(sid)
    assert [m["message"].startswith("UNPARSED") for m in msgs] == [True, True]


def test_unparsed_seen_set_is_bounded():
    dp._UNPARSED_SEEN.clear()
    for i in range(dp._UNPARSED_SEEN_MAX + 10):
        dp._UNPARSED_SEEN.add(str(i))
    dp._log_unparsed("новый")
    assert len(dp._UNPARSED_SEEN) == 1
