"""An entry belongs to a single continuous source position."""

import pytest

from app.services.copy_decision import SOURCE_CLOSED, SOURCE_HISTORY_UNKNOWN, check_source_lifecycle
from app.services.copy_signal_service import plan_source_fill


def signal(key, direction, start, size, at=2):
    return {
        "externalFillId": key,
        "timestampMs": at,
        "coin": "BTC",
        "price": "10",
        "size": str(size),
        "rawJson": {"dir": direction, "startPosition": str(start)},
    }


@pytest.mark.parametrize(
    ("following", "reason"),
    [
        ([], None),
        ([signal("1", "Close Long", 10, 4)], None),
        ([signal("2", "Close Long", 6, 6), signal("10", "Close Long", 10, 4)], SOURCE_CLOSED),
        ([signal("1", "Close Long", 10, 10), signal("2", "Open Long", 0, 5)], SOURCE_CLOSED),
        ([signal("1", "Long > Short", 10, 12)], SOURCE_CLOSED),
        ([signal("1", "Liquidated Isolated Long", 10, 10)], SOURCE_CLOSED),
        ([signal("1", "Auto-Deleveraging", 10, 10)], SOURCE_CLOSED),
        ([signal("1", "Auto-Deleveraging", 10, 2)], None),
        ([signal("1", "Close Short", -10, 10)], SOURCE_HISTORY_UNKNOWN),
        ([signal("1", "Close Long", 7, 7)], SOURCE_HISTORY_UNKNOWN),
        ([signal("1", "Close Long", 10, 11)], SOURCE_HISTORY_UNKNOWN),
        ([signal("1", "Unrecognized", 10, 10)], SOURCE_HISTORY_UNKNOWN),
    ],
)
def test_source_long_lifetime(following, reason):
    entry = signal("0", "Open Long", 0, 10, 1)
    assert check_source_lifecycle(entry, plan_source_fill(entry)[0], following).reason == reason


def test_a_flip_starts_a_new_short_and_later_adds_end_with_it():
    flip = signal("1", "Long > Short", 8, 10, 1)
    add = signal("2", "Open Short", -2, 1)
    close = signal("3", "Short > Long", -3, 5, 3)
    assert check_source_lifecycle(flip, plan_source_fill(flip)[1], [add]).status == "open"
    assert check_source_lifecycle(flip, plan_source_fill(flip)[1], [close, add]).status == "closed"
    assert check_source_lifecycle(add, plan_source_fill(add)[0], [close]).status == "closed"
