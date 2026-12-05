import logging

import pytest

from app.core.logging import NOISY_LOGGERS, configure_logging


@pytest.fixture(autouse=True)
def restore_logger_levels() -> None:
    levels = {name: logging.getLogger(name).level for name in NOISY_LOGGERS}
    yield
    for name, level in levels.items():
        logging.getLogger(name).setLevel(level)


@pytest.mark.parametrize("name", NOISY_LOGGERS)
def test_request_loggers_stay_quiet_at_info(name: str) -> None:
    configure_logging("info")

    assert not logging.getLogger(name).isEnabledFor(logging.INFO)
    assert logging.getLogger(name).isEnabledFor(logging.WARNING)


@pytest.mark.parametrize("name", NOISY_LOGGERS)
def test_a_stricter_log_level_also_applies_to_request_loggers(name: str) -> None:
    configure_logging("error")

    assert not logging.getLogger(name).isEnabledFor(logging.WARNING)
