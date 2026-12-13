"""What a business paid Kyo: the record, registering it and giving it back."""
from datetime import date, timedelta

import pytest
from django.utils import timezone

from apps.commons.dates import add_months, one_month_after
from apps.tenancy.models import KyoPayment, Tenant
from apps.tenancy.payments import register_payment

pytestmark = pytest.mark.django_db


def test_a_payment_outlives_its_tenant():
    studio = Tenant.objects.create(name='Studio', slug='studio')
    payment = KyoPayment.objects.create(
        tenant=studio, tenant_name=studio.name, amount=150_000, months=1, lines=[], paid_on=date(2026, 12, 1),
    )

    studio.delete()

    payment.refresh_from_db()
    assert (payment.tenant, payment.tenant_name, payment.amount) == (None, 'Studio', 150_000)


def pay(studio, months=1, amount=100_000, **fields):
    fields.setdefault('paid_on', timezone.localdate())
    return register_payment(studio, months=months, amount=amount, **fields)


@pytest.fixture
def tenant(db):
    def make(paid_until=None, status=Tenant.Status.ACTIVE):
        return Tenant.objects.create(
            name='Studio', slug='studio', status=status, paid_until=paid_until
        )
    return make


def test_registering_a_payment_extends_a_month_from_today_when_lapsed(tenant):
    """A tenant who paid late does not owe us the days they spent locked out:
    the new period starts now, not where the old one died."""
    today = timezone.localdate()
    studio = tenant(paid_until=today - timedelta(days=20))

    pay(studio)

    studio.refresh_from_db()
    assert studio.paid_until == one_month_after(today)


def test_registering_a_payment_stacks_on_time_still_left(tenant):
    """Paying early must not throw away what is unused, or being punctual costs
    the customer days."""
    today = timezone.localdate()
    remaining = today + timedelta(days=10)
    studio = tenant(paid_until=remaining)

    pay(studio)

    studio.refresh_from_db()
    assert studio.paid_until == one_month_after(remaining)


@pytest.mark.parametrize('months', [3, 6])
def test_paying_ahead_counts_the_months_from_the_original_day(tenant, months):
    """Not one month chained N times: from a 31st, chaining drifts to the 28th."""
    remaining = timezone.localdate() + timedelta(days=10)
    studio = tenant(paid_until=remaining)

    pay(studio, months=months)

    studio.refresh_from_db()
    assert studio.paid_until == add_months(remaining, months)


def test_a_first_payment_starts_the_clock_from_today(tenant):
    """How a new paying tenant begins. A founder is simply never given one."""
    studio = tenant(paid_until=None)

    pay(studio, months=3)

    studio.refresh_from_db()
    assert studio.paid_until == add_months(timezone.localdate(), 3)


def test_registering_a_payment_lifts_a_suspension(tenant):
    studio = tenant(paid_until=timezone.localdate() - timedelta(days=3), status=Tenant.Status.SUSPENDED)

    pay(studio)

    studio.refresh_from_db()
    assert studio.status == Tenant.Status.ACTIVE


def test_registering_a_payment_does_not_reopen_a_closed_tenant(tenant):
    """CLOSED means they left. Money arriving does not undo that on its own --
    somebody has to decide to take them back."""
    studio = tenant(status=Tenant.Status.CLOSED)

    pay(studio)

    studio.refresh_from_db()
    assert studio.status == Tenant.Status.CLOSED
    # The period still moved: what is being tested is that access did not.
    assert studio.paid_until == one_month_after(timezone.localdate())


def test_the_row_says_what_arrived_and_what_it_did(tenant, admin_user):
    today = timezone.localdate()
    remaining = today + timedelta(days=2)
    studio = tenant(paid_until=remaining)

    pay(studio, amount=90_000, paid_on=today - timedelta(days=1), reference='TRX-1', recorded_by=admin_user)

    payment = studio.kyo_payments.get()
    assert (payment.tenant_name, payment.amount, payment.reference) == ('Studio', 90_000, 'TRX-1')
    assert (payment.paid_until_before, payment.paid_until_after) == (remaining, one_month_after(remaining))
    assert payment.lines == [{'concept': 'base', 'quantity': 1, 'amount': 100_000}]
    assert payment.recorded_by == admin_user


def test_money_that_buys_nothing_is_recorded_and_moves_nothing(tenant):
    yesterday = timezone.localdate() - timedelta(days=1)
    studio = tenant(paid_until=yesterday, status=Tenant.Status.SUSPENDED)

    payment = pay(studio, months=0)

    studio.refresh_from_db()
    assert (studio.paid_until, studio.status) == (yesterday, Tenant.Status.SUSPENDED)
    assert payment.paid_until_after == yesterday


@pytest.mark.parametrize('day, months, expected', [
    (date(2027, 1, 31), 1, date(2027, 2, 28)),
    (date(2028, 1, 31), 1, date(2028, 2, 29)),
    (date(2027, 12, 31), 3, date(2028, 3, 31)),
])
def test_a_payment_on_a_31st_clamps_only_the_month_it_lands_on(tenant, monkeypatch, day, months, expected):
    monkeypatch.setattr('django.utils.timezone.localdate', lambda *args: day)

    assert pay(tenant(), months=months).paid_until_after == expected
