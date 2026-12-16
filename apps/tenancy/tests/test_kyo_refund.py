"""Giving money back: who qualifies, and what it does to the account."""
from datetime import timedelta

import pytest
from django.utils import timezone

from apps.tenancy import pricing
from apps.tenancy.models import KyoPayment, Tenant
from apps.tenancy.payments import RefundRefused, refund_payment, register_payment

pytestmark = pytest.mark.django_db

WITHDRAWAL, EXCESS = KyoPayment.Refund.WITHDRAWAL, KyoPayment.Refund.EXCESS


@pytest.fixture
def today():
    return timezone.localdate()


@pytest.fixture
def studio(today):
    return Tenant.objects.create(name='Studio', slug='studio', paid_until=today + timedelta(days=5))


def pay(studio, months=1, days_ago=0, amount=100_000):
    paid_on = timezone.localdate() - timedelta(days=days_ago)
    return register_payment(studio, months=months, amount=amount, paid_on=paid_on)


def refund(payment, kind=WITHDRAWAL, amount=None, requested_on=None):
    today = timezone.localdate()
    return refund_payment(
        payment, kind=kind, amount=payment.amount if amount is None else amount,
        requested_on=requested_on or today, refunded_on=today,
    )


@pytest.mark.parametrize('months', [1, 6])
def test_a_withdrawal_gives_it_all_back_and_rewinds(studio, today, months):
    payment = refund(pay(studio, months=months, days_ago=7))

    studio.refresh_from_db()
    assert studio.paid_until == today + timedelta(days=5)
    assert (payment.refund_kind, payment.refund_amount, payment.refunded_on) == (WITHDRAWAL, 100_000, today)


def test_past_the_window_it_is_refused(studio):
    payment = pay(studio, days_ago=8)

    with pytest.raises(RefundRefused, match='7 days'):
        refund(payment)

    studio.refresh_from_db()
    assert studio.paid_until == payment.paid_until_after


def test_a_slow_answer_does_not_cost_the_refund(studio, today):
    """Asked on day 7, processed on day 12."""
    refund(pay(studio, days_ago=12), requested_on=today - timedelta(days=5))


def test_a_late_payer_goes_back_to_read_only(studio, today):
    studio.paid_until = today - timedelta(days=1)
    studio.save()

    refund(pay(studio))

    studio.refresh_from_db()
    assert pricing.billing_state(studio, today) == pricing.READ_ONLY


def test_an_older_payment_waits_for_the_newer_one(studio, today):
    older, newer = pay(studio), pay(studio)

    with pytest.raises(RefundRefused, match='later payment first'):
        refund(older)
    refund(newer)
    refund(older)

    studio.refresh_from_db()
    assert studio.paid_until == today + timedelta(days=5)


def test_a_date_edited_by_hand_is_not_overwritten(studio, today):
    payment = pay(studio)
    Tenant.objects.filter(pk=studio.pk).update(paid_until=today + timedelta(days=90))

    with pytest.raises(RefundRefused, match='by hand'):
        refund(payment)


def test_a_refunded_first_payment_is_not_a_trial_again(studio):
    studio.start_trial(timezone.localdate())

    refund(pay(studio))

    studio.refresh_from_db()
    assert not pricing.on_trial(studio)


def test_an_excess_moves_nothing_and_has_no_deadline(studio):
    payment = pay(studio, days_ago=300, amount=150_000)

    refund(payment, EXCESS, amount=50_000)

    studio.refresh_from_db()
    assert studio.paid_until == payment.paid_until_after


def test_a_second_transfer_is_given_back_whole(studio):
    assert refund(pay(studio, months=0), EXCESS).refund_amount == 100_000


@pytest.mark.parametrize('months, kind, amount', [
    (1, EXCESS, 0), (1, EXCESS, 100_001), (1, EXCESS, 100_000), (1, WITHDRAWAL, 50_000), (0, WITHDRAWAL, 100_000),
])
def test_amounts_that_do_not_fit_the_kind_are_refused(studio, months, kind, amount):
    with pytest.raises(RefundRefused):
        refund(pay(studio, months=months), kind, amount=amount)


def test_one_refund_per_payment(studio):
    payment = pay(studio, amount=150_000)
    refund(payment, EXCESS, amount=50_000)

    with pytest.raises(RefundRefused, match='already'):
        refund(payment)


def test_a_deleted_business_can_still_be_refunded(studio):
    payment = pay(studio)
    studio.delete()
    payment.refresh_from_db()

    assert refund(payment).refund_amount == 100_000
