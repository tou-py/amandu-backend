"""The month arithmetic everything billed rests on."""
from datetime import date

import pytest

from apps.commons.dates import one_month_after


@pytest.mark.parametrize(
    'start, expected',
    [
        (date(2026, 1, 15), date(2026, 2, 15)),
        # December rolls the year, which is where naive month + 1 breaks.
        (date(2026, 12, 5), date(2027, 1, 5)),
        # The clamp: February has no 31st, and the answer is its last day, not
        # a crash and not a date in March.
        (date(2026, 1, 31), date(2026, 2, 28)),
        # ...and it knows which Februaries have 29.
        (date(2028, 1, 31), date(2028, 2, 29)),
        (date(2026, 3, 31), date(2026, 4, 30)),
    ],
)
def test_one_month_after(start, expected):
    assert one_month_after(start) == expected
