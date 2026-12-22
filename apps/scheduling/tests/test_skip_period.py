"""
"No vino ese mes": dropping one owed period from a plan, so it is neither owed
nor covered, while the months around it keep their anchor and their payments.
"""

from datetime import date, datetime, time
from zoneinfo import ZoneInfo

import pytest
from django.urls import reverse

from apps.accounts.models import Membership
from apps.commons.tests.helpers import api
from apps.scheduling.models import AppointmentClient, Client, Plan, Subscription
from apps.scheduling.tests.test_billing_api import at, member, turn
from apps.tenancy.models import Tenant


@pytest.fixture
def studio(db):
    return Tenant.objects.create(name='Studio', slug='studio', country='PY', addon_cobros=True)


@pytest.fixture
def desk(django_user_model, studio):
    return member(django_user_model, studio, Membership.Role.COORDINATOR, 'desk@example.com')[0]


@pytest.fixture
def teacher(django_user_model, studio):
    return member(django_user_model, studio, Membership.Role.STAFF, 't@example.com', attends=True)[1]


@pytest.fixture
def pilates(studio):
    return Plan.objects.create(tenant=studio, name='Pilates 8', price=350000, sessions_per_period=8)


@pytest.fixture
def ada(studio):
    return Client.objects.create(tenant=studio, name='Ada')


@pytest.fixture
def today_is(monkeypatch, studio):
    def set_today(day):
        moment = datetime.combine(day, time(12), tzinfo=ZoneInfo(studio.timezone))
        monkeypatch.setattr('django.utils.timezone.now', lambda: moment)
    return set_today


def skip(http, subscription, period):
    url = reverse('scheduling:subscription-skip-period', args=[subscription.pk])
    return http.post(url, {'period': period}, format='json')


def pay(subscription, period, **fields):
    return subscription.cash_entries.create(
        tenant=subscription.tenant, kind='income', amount=350000, occurred_on=period, concept='x',
        client=subscription.client, period=period, **fields,
    )


def owed(http, client):
    summary = http.get(reverse('scheduling:client-detail', args=[client.pk])).data['billing_summary']
    return [period['start'] for period in summary['owed_periods']]


def test_a_skipped_month_is_no_longer_owed_and_later_payments_follow(desk, studio, pilates, ada, today_is):
    today_is(date(2026, 12, 22))
    sub = Subscription.objects.create(tenant=studio, client=ada, plan=pilates, start_date='2026-10-08')
    pay(sub, '2026-10-08')
    december = pay(sub, '2026-12-08')
    http = api(desk, studio)

    res = skip(http, sub, '2026-11-08')

    assert res.status_code == 200
    assert res.data['start_date'] == '2026-12-08'
    sub.refresh_from_db()
    december.refresh_from_db()
    assert sub.end_date == date(2026, 11, 7)
    assert december.subscription_id == res.data['id']
    assert owed(http, ada) == []


def test_a_skip_keeps_an_anchor_of_31_through_a_leap_february(desk, studio, pilates, ada, today_is):
    today_is(date(2028, 4, 15))
    sub = Subscription.objects.create(tenant=studio, client=ada, plan=pilates, start_date='2027-12-31')
    http = api(desk, studio)

    assert skip(http, sub, '2028-01-31').data['start_date'] == '2028-02-29'
    assert owed(http, ada) == ['2027-12-31', '2028-02-29', '2028-03-31']


def test_skipping_the_first_month_moves_the_start(desk, studio, pilates, ada, today_is):
    today_is(date(2027, 1, 5))
    sub = Subscription.objects.create(tenant=studio, client=ada, plan=pilates, start_date='2026-10-31')
    http = api(desk, studio)

    res = skip(http, sub, '2026-10-31')

    assert (res.data['id'], res.data['start_date']) == (sub.pk, '2026-11-30')
    assert owed(http, ada) == ['2026-11-30', '2026-12-31']


@pytest.mark.parametrize('period, code', [
    ('2026-11-09', 'not_an_owed_period'),  # not where a period starts
    ('2027-01-08', 'not_an_owed_period'),  # has not started yet
    ('2026-09-08', 'not_an_owed_period'),  # before the plan
    ('2026-10-08', 'period_paid'),
])
def test_only_an_owed_unpaid_period_is_skipped(desk, studio, pilates, ada, today_is, period, code):
    today_is(date(2026, 12, 22))
    sub = Subscription.objects.create(tenant=studio, client=ada, plan=pilates, start_date='2026-10-08')
    pay(sub, '2026-10-08')

    res = skip(api(desk, studio), sub, period)

    assert (res.status_code >= 400, res.data['code']) == (True, code)
    assert Subscription.objects.get().end_date is None


def test_a_month_with_turns_attended_is_not_skipped(desk, studio, teacher, pilates, ada, today_is):
    """Those turns would turn into per-turn charges unannounced. A no-show does not count."""
    today_is(date(2026, 12, 22))
    sub = Subscription.objects.create(tenant=studio, client=ada, plan=pilates, start_date='2026-10-08')
    came = turn(studio, teacher, [ada], start=at(studio, date(2026, 11, 20)))
    missed = turn(studio, teacher, [ada], start=at(studio, date(2026, 11, 13)))
    AppointmentClient.objects.filter(appointment=missed).update(attendance='no_show')
    http = api(desk, studio)

    refused = skip(http, sub, '2026-11-08')
    AppointmentClient.objects.filter(appointment=came).update(attendance='no_show')
    allowed = skip(http, sub, '2026-11-08')

    assert (refused.status_code, refused.data['code']) == (409, 'period_has_turns')
    assert allowed.status_code == 200


def test_staff_cannot_skip_a_month(django_user_model, studio, pilates, ada, today_is):
    today_is(date(2026, 12, 22))
    sub = Subscription.objects.create(tenant=studio, client=ada, plan=pilates, start_date='2026-10-08')
    staff = member(django_user_model, studio, Membership.Role.STAFF, 's@example.com')[0]

    assert skip(api(staff, studio), sub, '2026-11-08').status_code == 403
