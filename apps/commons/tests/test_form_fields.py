from datetime import timedelta

import pytest
from django.core.exceptions import ValidationError
from django.utils import timezone

from apps.commons.form_fields import GuaraniesField, PastDateField


@pytest.mark.parametrize('typed, amount', [
    ('150.000', 150_000), ('1.150.000', 1_150_000), ('150 000', 150_000), ('90000', 90_000),
])
def test_the_amount_is_read_the_way_it_is_written_here(typed, amount):
    """Django reads 150.000 as 150."""
    assert GuaraniesField().clean(typed) == amount


def test_a_suggested_amount_shows_its_thousands_and_reads_back():
    shown = GuaraniesField().prepare_value(1_150_000)

    assert shown == '1.150.000'
    assert GuaraniesField().clean(shown) == 1_150_000


@pytest.mark.parametrize('typed', ['', '150.5', '15.00', '-5', 'mil'])
def test_anything_else_is_refused(typed):
    with pytest.raises(ValidationError):
        GuaraniesField().clean(typed)


def test_a_past_date_may_be_today_but_not_later():
    today = timezone.localdate()

    assert PastDateField().clean(str(today)) == today
    with pytest.raises(ValidationError):
        PastDateField().clean(str(today + timedelta(days=1)))
