"""
The reminder sweep. Every test here drives the real command against the real
database and fakes exactly one thing: the HTTP call to the push service.

What is being proven is the SELECTION -- which appointments come due, whose
devices hear about it, and what stops a second reminder -- because that is where
the behaviour lives. pywebpush's own encryption is its business.
"""
import json
from contextlib import contextmanager
from datetime import date, datetime, timedelta
from unittest.mock import patch
from zoneinfo import ZoneInfo

import pytest
from django.contrib.auth import get_user_model
from django.core.management import call_command
from django.core.management.base import CommandError
from django.utils import timezone
from pywebpush import WebPushException

from apps.accounts.models import Membership, Notification, PushSubscription
from apps.scheduling import notify
from apps.scheduling.models import Appointment, Category, Client, Plan, Service, Subscription
from apps.tenancy.models import Tenant


@pytest.fixture(autouse=True)
def vapid(settings):
    """Every test but one runs with push configured; the command refuses to start
    otherwise, which is itself a test below."""
    settings.VAPID_PRIVATE_KEY = 'test-private-key'
    settings.VAPID_SUBJECT = 'mailto:test@example.com'


@pytest.fixture
def salon(db):
    return Tenant.objects.create(name='Salon', slug='salon', timezone='America/Argentina/Buenos_Aires', addon_cobros=True)


@pytest.fixture
def stylist(db, django_user_model, salon):
    user = django_user_model.objects.create_user(email='s@example.com', password='pw')
    Membership.objects.create(
        user=user, tenant=salon, role=Membership.Role.STAFF, attends_appointments=True
    )
    return user


@pytest.fixture
def subscription(stylist):
    return PushSubscription.objects.create(
        user=stylist,
        endpoint='https://push.example.com/abc',
        p256dh='key-material',
        auth='auth-secret',
    )


@pytest.fixture
def service(salon):
    category = Category.objects.create(tenant=salon, name='Hair')
    return Service.objects.create(
        tenant=salon, category=category, name='Corte', duration=timedelta(minutes=30)
    )


@pytest.fixture
def booking(salon, stylist, service):
    """Books an appointment `minutes` from now for the stylist."""

    def _book(minutes):
        start = timezone.now() + timedelta(minutes=minutes)
        appointment = Appointment.objects.create(
            tenant=salon,
            professional=stylist.memberships.get(),
            service=service,
            start=start,
            end=start + service.duration,
        )
        client = Client.objects.create(tenant=salon, name='Ana')
        appointment.clients.add(client)
        return appointment

    return _book


@pytest.fixture
def sent():
    """Stands in for the push service. Yields the mock so a test can read what
    was delivered, or make the next delivery fail."""
    with patch('apps.scheduling.management.commands.send_reminders.webpush') as mock:
        yield mock


def test_refuses_to_run_without_vapid_keys(db, settings):
    settings.VAPID_PRIVATE_KEY = ''

    with pytest.raises(CommandError, match='not configured'):
        call_command('send_reminders')


def test_reminds_an_appointment_inside_the_lead_window(booking, subscription, sent):
    appointment = booking(minutes=20)  # default lead is 30

    call_command('send_reminders')

    assert sent.call_count == 1
    appointment.refresh_from_db()
    assert appointment.reminder_sent_at is not None


def test_stays_quiet_until_the_lead_window_opens(booking, subscription, sent):
    appointment = booking(minutes=90)

    call_command('send_reminders')

    assert sent.call_count == 0
    appointment.refresh_from_db()
    assert appointment.reminder_sent_at is None


def test_honours_a_longer_lead_time_on_the_user(booking, subscription, sent, stylist):
    stylist.reminder_lead = timedelta(hours=2)
    stylist.save(update_fields=['reminder_lead'])
    booking(minutes=90)  # outside the default 30, inside this user's 2 hours

    call_command('send_reminders')

    assert sent.call_count == 1


def test_never_reminds_twice(booking, subscription, sent):
    booking(minutes=20)

    call_command('send_reminders')
    call_command('send_reminders')

    assert sent.call_count == 1


def test_a_late_sweep_still_reminds_an_appointment_that_has_not_started(
    booking, subscription, sent
):
    """The self-healing property: the cron was down when this came due, and the
    turn has not happened yet, so it is still worth saying."""
    booking(minutes=2)

    call_command('send_reminders')

    assert sent.call_count == 1


def test_ignores_an_appointment_that_already_started(booking, subscription, sent):
    booking(minutes=-5)

    call_command('send_reminders')

    assert sent.call_count == 0


def test_ignores_a_cancelled_appointment(booking, subscription, sent):
    appointment = booking(minutes=20)
    appointment.cancel(reason='client called off')

    call_command('send_reminders')

    assert sent.call_count == 0


def test_sends_to_every_device_the_professional_registered(booking, stylist, subscription, sent):
    PushSubscription.objects.create(
        user=stylist,
        endpoint='https://push.example.com/laptop',
        p256dh='other-material',
        auth='other-secret',
    )
    booking(minutes=20)

    call_command('send_reminders')

    assert sent.call_count == 2


def test_leaves_the_appointment_unmarked_when_nobody_is_subscribed(booking, sent):
    """Not marked as sent: allowing notifications five minutes from now should
    still get this person their reminder."""
    appointment = booking(minutes=20)

    call_command('send_reminders')

    assert sent.call_count == 0
    appointment.refresh_from_db()
    assert appointment.reminder_sent_at is None


def test_does_not_remind_a_professional_about_someone_elses_appointment(
    booking, subscription, salon, service, django_user_model, sent
):
    other = django_user_model.objects.create_user(email='o@example.com', password='pw')
    membership = Membership.objects.create(
        user=other, tenant=salon, role=Membership.Role.STAFF, attends_appointments=True
    )
    start = timezone.now() + timedelta(minutes=20)
    Appointment.objects.create(
        tenant=salon,
        professional=membership,
        service=service,
        start=start,
        end=start + service.duration,
    )

    call_command('send_reminders')

    # The subscribed stylist has no appointment of their own, and the one that is
    # due belongs to a colleague with no device registered.
    assert sent.call_count == 0


def test_the_payload_reads_in_the_tenants_timezone(booking, subscription, sent, salon):
    """A phone in another zone must still show the hour written in the agenda."""
    appointment = booking(minutes=20)
    local = appointment.start.astimezone(
        __import__('zoneinfo').ZoneInfo(salon.timezone)
    )

    call_command('send_reminders')

    payload = sent.call_args.kwargs['data']
    assert f'{local:%H:%M}' in payload
    assert 'Corte' in payload
    assert 'Ana' in payload


def test_a_reminder_asks_to_wake_the_phone_and_knows_when_it_is_stale(
    booking, subscription, sent, salon
):
    """Normal urgency may wait for a sleeping phone to wake up on its own. One
    shown after the start anyway needs the hour to say so (sw.ts)."""
    appointment = booking(minutes=20)
    local = appointment.start.astimezone(ZoneInfo(salon.timezone))

    call_command('send_reminders')

    assert sent.call_args.kwargs['headers'] == {'Urgency': 'high'}
    payload = json.loads(sent.call_args.kwargs['data'])
    assert datetime.fromisoformat(payload['start']) == appointment.start
    assert payload['late_title'] == f'Este turno era a las {local:%H:%M}'
    # Tapping it opens that turn over the agenda, not just the app.
    assert payload['url'] == f'/?turno={appointment.pk}'


def test_other_notices_do_not_ask_for_urgency(cancellation, subscription, sent):
    cancellation()

    call_command('send_reminders')

    assert sent.call_args.kwargs['headers'] == {'Urgency': 'normal'}


@pytest.mark.parametrize('status_code', [404, 410])
def test_prunes_a_subscription_the_push_service_reports_gone(
    booking, subscription, sent, status_code
):
    """RFC 8030: a push service answers 404 once a subscription has expired.
    Deleting the row IS the unsubscribe path -- there is nothing else to clean."""
    response = type('Response', (), {'status_code': status_code})()
    sent.side_effect = WebPushException('gone', response=response)
    appointment = booking(minutes=20)

    call_command('send_reminders')

    assert not PushSubscription.objects.filter(pk=subscription.pk).exists()
    appointment.refresh_from_db()
    # Nothing was delivered, so nothing was said: leave it for the next sweep.
    assert appointment.reminder_sent_at is None


def test_keeps_the_subscription_when_the_push_service_merely_errors(
    booking, subscription, sent
):
    """A 500 is the push service having a bad day, not the browser going away.
    Deleting on it would silence a device that is perfectly alive."""
    response = type('Response', (), {'status_code': 500})()
    sent.side_effect = WebPushException('server error', response=response)
    booking(minutes=20)

    call_command('send_reminders')

    assert PushSubscription.objects.filter(pk=subscription.pk).exists()


@pytest.fixture
def laptop(stylist):
    return PushSubscription.objects.create(
        user=stylist, endpoint='https://push.example.com/laptop', p256dh='k', auth='a'
    )


def failing_phone(sent, error, times):
    """The laptop always accepts; the phone raises `error` its first `times`
    tries. Returns the endpoints tried, in order."""
    tried = []

    def push(subscription_info, **kwargs):
        endpoint = subscription_info['endpoint']
        tried.append(endpoint)
        if endpoint.endswith('/abc') and tried.count(endpoint) <= times:
            raise error

    sent.side_effect = push
    return tried


@pytest.mark.parametrize('notice', ['reminder', 'cancellation'])
def test_retries_the_device_that_failed_while_another_accepted(
    booking, cancellation, subscription, laptop, sent, notice
):
    """One acceptance marks the row as sent, so no later sweep comes back for
    the phone: this run is its only other chance."""
    booking(minutes=20) if notice == 'reminder' else cancellation()
    tried = failing_phone(sent, TimeoutError('slow'), times=1)

    call_command('send_reminders')
    call_command('send_reminders')

    assert tried.count(subscription.endpoint) == 2
    assert tried.count(laptop.endpoint) == 1


@pytest.mark.parametrize('gone', ['member', 'account', 'tenant_suspended', 'tenant_closed'])
def test_nothing_reaches_the_phone_of_someone_without_access(
    booking, cancellation, subscription, salon, stylist, sent, gone
):
    """Their phone is still subscribed, and every notice names clients. The
    rows stay unsent, so access given back brings back what is still ahead."""
    appointment = booking(minutes=20)
    cancellation()
    if gone == 'member':
        stylist.memberships.update(status=Membership.Status.SUSPENDED)
    elif gone == 'account':
        stylist.is_active = False
        stylist.save(update_fields=['is_active'])
    else:
        Tenant.objects.filter(pk=salon.pk).update(status=gone.removeprefix('tenant_'))

    call_command('send_reminders')

    assert sent.call_count == 0
    appointment.refresh_from_db()
    assert appointment.reminder_sent_at is None


def test_nothing_is_filed_for_a_suspended_member(salon, stylist, booking):
    """Who booked a turno hears of changes to it, but not after leaving: months
    of notices would be waiting the day they come back."""
    appointment = booking(minutes=600)
    Membership.objects.filter(user=stylist).update(status=Membership.Status.SUSPENDED)
    appointment.refresh_from_db()

    notify.notify(notify.CANCELLED, appointment=appointment)

    assert not Notification.objects.exists()


def test_suspended_in_one_business_still_hears_from_the_other(
    booking, subscription, stylist, sent
):
    booking(minutes=20)
    other = Tenant.objects.create(name='Otro', slug='otro')
    Membership.objects.create(user=stylist, tenant=other, status=Membership.Status.SUSPENDED)

    call_command('send_reminders')

    assert sent.call_count == 1


def test_a_device_nobody_opened_in_two_months_is_skipped(
    booking, cancellation, subscription, laptop, sent
):
    """An uninstalled app never says goodbye, and its push service may go on
    accepting messages for it."""
    subscription.last_seen_at = timezone.now() - timedelta(days=61)
    subscription.save(update_fields=['last_seen_at'])
    booking(minutes=20)
    cancellation()

    call_command('send_reminders')

    endpoints = [call.kwargs['subscription_info']['endpoint'] for call in sent.call_args_list]
    assert endpoints == [laptop.endpoint] * 2
    assert PushSubscription.objects.filter(pk=subscription.pk).exists()


def test_a_device_that_is_gone_is_not_retried(booking, subscription, laptop, sent):
    response = type('Response', (), {'status_code': 410})()
    booking(minutes=20)
    tried = failing_phone(sent, WebPushException('gone', response=response), times=9)

    call_command('send_reminders')

    assert tried.count(subscription.endpoint) == 1


def test_when_every_device_fails_the_next_sweep_is_the_retry(booking, subscription, sent):
    """Retrying here too would double the time an outage holds the lock."""
    appointment = booking(minutes=20)
    tried = failing_phone(sent, TimeoutError('slow'), times=1)

    call_command('send_reminders')
    assert len(tried) == 1

    call_command('send_reminders')
    assert len(tried) == 2
    appointment.refresh_from_db()
    assert appointment.reminder_sent_at is not None


# --------------------------------------------------------------- notifications
#
# The other half of the same tick. Same shape of proof: selection and
# idempotency, with the HTTP call faked.


@pytest.fixture
def cancellation(salon, stylist, booking):
    """A slot of the stylist's, called off by somebody else on the team."""

    # One manager for the whole fixture: created inside _cancel it would collide
    # on the unique email the second time a test calls it.
    manager = Membership.objects.create(
        user=get_user_model().objects.create_user(email='m@example.com', password='pw'),
        tenant=salon,
        role=Membership.Role.COORDINATOR,
    )

    def _cancel(minutes=600):
        # Far enough out to stay clear of the reminder lead window, so these
        # tests count notification pushes and nothing else. `minutes` exists
        # because two of them must not overlap on the same professional.
        appointment = booking(minutes)
        return Notification.objects.create(
            recipient=stylist.memberships.get(),
            actor=manager,
            appointment=appointment,
            verb=Notification.Verb.APPOINTMENT_CANCELLED,
        )

    return _cancel


def test_pushes_a_notification_nobody_has_been_told_about(cancellation, subscription, sent):
    notification = cancellation()

    call_command('send_reminders')

    assert sent.call_count == 1
    notification.refresh_from_db()
    assert notification.pushed_at is not None


def test_never_pushes_the_same_notification_twice(cancellation, subscription, sent):
    cancellation()

    call_command('send_reminders')
    call_command('send_reminders')

    assert sent.call_count == 1


def test_a_notification_waits_for_a_device_instead_of_being_marked_pushed(cancellation, sent):
    """No subscription yet: allowing them later must still deliver what waited."""
    notification = cancellation()

    call_command('send_reminders')

    assert sent.call_count == 0
    notification.refresh_from_db()
    assert notification.pushed_at is None


def test_the_push_says_who_cancelled_and_which_slot(cancellation, subscription, sent):
    notification = cancellation()

    call_command('send_reminders')

    payload = json.loads(sent.call_args.kwargs['data'])
    assert payload['title'] == 'Turno cancelado'
    assert 'canceló' in payload['body']
    assert 'Corte' in payload['body']
    assert payload['url'] == f'/?turno={notification.appointment_id}'


def test_survives_the_appointment_being_deleted_underneath_it(cancellation, subscription, sent):
    """`appointment` is SET_NULL, so the row outlives the booking it describes."""
    notification = cancellation()
    notification.appointment.delete()

    call_command('send_reminders')

    assert sent.call_count == 1
    payload = json.loads(sent.call_args.kwargs['data'])
    assert payload['title'] == 'Turno cancelado'
    # No turn left to open: the agenda, not a sheet that cannot load.
    assert payload['url'] == '/'


def test_two_cancellations_do_not_replace_each_other_on_the_device(
    cancellation, subscription, sent,
):
    """A shared tag means 'replace'. Distinct rows need distinct tags."""
    cancellation(minutes=600)
    cancellation(minutes=700)

    call_command('send_reminders')

    tags = {json.loads(call.kwargs['data'])['tag'] for call in sent.call_args_list}
    assert len(tags) == 2


def test_two_reminders_due_at_once_do_not_replace_each_other(
    booking, subscription, sent, stylist,
):
    """Same rule for reminders, which used to share one constant tag."""
    # A wide lead so both fall due on one sweep. They cannot simply be minutes
    # apart: no_overlap_per_professional forbids two 30-minute slots inside the
    # default 30-minute window for the same person.
    stylist.reminder_lead = timedelta(hours=3)
    stylist.save(update_fields=['reminder_lead'])
    booking(minutes=10)
    booking(minutes=70)

    call_command('send_reminders')

    tags = {json.loads(call.kwargs['data'])['tag'] for call in sent.call_args_list}
    assert len(tags) == 2


# --- The billing half of the sweep -----------------------------------------
#
# Same command, different subject: tenants whose paid period ran out lose access.
# What is being proven here is the SELECTION again -- who gets cut off and, just
# as importantly, who never does.


@pytest.fixture
def paid(db):
    def make(days, status=Tenant.Status.ACTIVE, slug=None):
        """A tenant paid through `days` from today; negative means lapsed."""
        return Tenant.objects.create(
            name=f'Tenant {days}',
            slug=slug or f'tenant-{days}-{status}',
            status=status,
            paid_until=timezone.localdate() + timedelta(days=days),
        )
    return make


def test_suspends_a_tenant_once_the_read_only_window_is_over(paid, sent):
    tenant = paid(days=-4)

    call_command('send_reminders')

    tenant.refresh_from_db()
    assert tenant.status == Tenant.Status.SUSPENDED


@pytest.mark.parametrize('days', [-1, -3])
def test_leaves_a_tenant_in_its_read_only_window_active(paid, sent, days):
    """Up to three days past paid_until it can still read; the permission
    refuses its writes (test_permissions), the sweep does not cut it off yet."""
    tenant = paid(days=days)

    call_command('send_reminders')

    tenant.refresh_from_db()
    assert tenant.status == Tenant.Status.ACTIVE


@pytest.fixture
def member_of(db, django_user_model):
    def make(tenant, role=Membership.Role.OWNER):
        user = django_user_model.objects.create_user(email=f'{role}@{tenant.slug}.com', password='pw')
        return Membership.objects.create(user=user, tenant=tenant, role=role)
    return make


def billing_notices():
    return Notification.objects.filter(verb=Notification.Verb.BILLING_DUE)


@pytest.mark.parametrize('days, told', [(4, False), (3, True), (0, True), (-2, True)])
def test_the_owner_is_told_from_three_days_before_paid_until(paid, sent, member_of, days, told):
    owner = member_of(paid(days=days))

    call_command('send_reminders')

    assert billing_notices().filter(recipient=owner).exists() == told


def test_the_billing_notice_goes_to_the_owner_only_once_a_day(paid, sent, member_of):
    tenant = paid(days=1)
    owner = member_of(tenant)
    member_of(tenant, role=Membership.Role.ADMIN)

    call_command('send_reminders')
    call_command('send_reminders')

    assert [n.recipient for n in billing_notices()] == [owner]


def test_a_tenant_without_an_expiry_is_never_told_to_pay(salon, sent, member_of):
    member_of(salon)

    call_command('send_reminders')

    assert not billing_notices().exists()


def test_the_billing_push_opens_the_business_page(paid, sent, member_of):
    owner = member_of(paid(days=-1))
    PushSubscription.objects.create(user=owner.user, endpoint='https://push.example/o', p256dh='k', auth='a')

    call_command('send_reminders')

    payload = json.loads(sent.call_args.kwargs['data'])
    assert payload['url'] == '/negocio'
    assert 'solo lectura' in payload['body']


def test_leaves_a_tenant_paid_through_today_alone(paid, sent):
    """The comparison is against a date, not an instant: paid through the 31st
    means working all of the 31st, not until midnight of the 30th."""
    tenant = paid(days=0)

    call_command('send_reminders')

    tenant.refresh_from_db()
    assert tenant.status == Tenant.Status.ACTIVE


def test_never_suspends_a_tenant_without_an_expiry(salon, sent):
    """NULL paid_until is the default and means 'never expires' -- every tenant
    onboarded before billing existed is one, and none of them may be cut off."""
    assert salon.paid_until is None

    call_command('send_reminders')

    salon.refresh_from_db()
    assert salon.status == Tenant.Status.ACTIVE


def test_does_not_resurrect_a_closed_tenant(paid, sent):
    """CLOSED is terminal: they left. Only ACTIVE tenants are swept, so the
    status must survive untouched rather than be rewritten to SUSPENDED."""
    tenant = paid(days=-30, status=Tenant.Status.CLOSED)

    call_command('send_reminders')

    tenant.refresh_from_db()
    assert tenant.status == Tenant.Status.CLOSED


def test_suspends_even_when_push_is_not_configured(paid, settings):
    """The ordering guarantee: collecting money does not depend on VAPID keys.
    The command still refuses to go on to the push half, and that is the point --
    the suspension already happened before it did."""
    settings.VAPID_PRIVATE_KEY = ''
    tenant = paid(days=-4)

    with pytest.raises(CommandError, match='not configured'):
        call_command('send_reminders')

    tenant.refresh_from_db()
    assert tenant.status == Tenant.Status.SUSPENDED


# --- The plan digest ------------------------------------------------------------
#
# Once a day, from 05:00 in each business's own timezone, owners and admins hear
# who owes. The clock is the subject here, so every test pins it: `clock(...)`
# sets the instant the whole sweep (and the billing rules under it) believes it
# is.

UTC = ZoneInfo('UTC')


@contextmanager
def clock(*args):
    with patch('django.utils.timezone.now', return_value=datetime(*args, tzinfo=UTC)):
        yield


@pytest.fixture
def team(db, django_user_model):
    """Every role in a tenant, so a test can tell who heard the digest."""

    def make(tenant):
        members = {}
        for role in Membership.Role.values:
            user = django_user_model.objects.create_user(email=f'{role}@{tenant.slug}.com', password='pw')
            members[role] = Membership.objects.create(user=user, tenant=tenant, role=role)
        return members

    return make


@pytest.fixture
def owing(db):
    """A client of `tenant` who has owed a plan since August 2026."""

    def make(tenant):
        plan = Plan.objects.create(tenant=tenant, name='Pilates', price=250000)
        client = Client.objects.create(tenant=tenant, name='Ana')
        return Subscription.objects.create(tenant=tenant, client=client, plan=plan, start_date=date(2026, 8, 1))

    return make


def digests():
    return Notification.objects.filter(verb=Notification.Verb.PLAN_DIGEST)


def test_the_digest_reaches_owners_and_admins_only(salon, team, owing, sent):
    members = team(salon)
    owing(salon)

    with clock(2026, 10, 2, 8, 0):  # 05:00 in Buenos Aires
        call_command('send_reminders')

    assert sorted(n.recipient.role for n in digests()) == ['admin', 'owner']
    assert {n.recipient for n in digests()} == {members['owner'], members['admin']}


def test_no_digest_before_five_in_the_morning_local_time(salon, team, owing, sent):
    team(salon)
    owing(salon)

    with clock(2026, 10, 2, 7, 59):  # 04:59 in Buenos Aires, 07:59 on the server
        call_command('send_reminders')

    assert not digests().exists()
    salon.refresh_from_db()
    assert salon.plan_digest_date is None


def test_one_digest_a_day_however_often_the_sweep_runs(salon, team, owing, sent):
    team(salon)
    owing(salon)

    for hour in (8, 9, 23):
        with clock(2026, 10, 2, hour, 0):
            call_command('send_reminders')
    assert digests().count() == 2
    first = set(digests().values_list('pk', flat=True))

    with clock(2026, 10, 3, 8, 0):  # the next local day
        call_command('send_reminders')
    # Filed again, and in place of yesterday's: still one per person.
    assert digests().count() == 2
    assert first.isdisjoint(digests().values_list('pk', flat=True))


def test_a_missed_morning_still_gets_its_digest_late(salon, team, owing, sent):
    """The server was down from Monday to Friday afternoon: Friday's digest
    goes out on the first run back, not never."""
    team(salon)
    owing(salon)
    Tenant.objects.filter(pk=salon.pk).update(plan_digest_date=date(2026, 9, 28))

    with clock(2026, 10, 2, 18, 0):  # 15:00 in Buenos Aires
        call_command('send_reminders')

    assert digests().count() == 2
    salon.refresh_from_db()
    assert salon.plan_digest_date == date(2026, 10, 2)


def test_nothing_owed_claims_the_day_and_sends_nothing(salon, team, sent):
    team(salon)
    plan = Plan.objects.create(tenant=salon, name='Pilates', price=250000)
    client = Client.objects.create(tenant=salon, name='Ana')
    # Starts in the future: nothing owed, nothing due soon.
    Subscription.objects.create(tenant=salon, client=client, plan=plan, start_date=date(2026, 11, 1))

    with clock(2026, 10, 2, 8, 0):
        call_command('send_reminders')

    assert not digests().exists()
    salon.refresh_from_db()
    assert salon.plan_digest_date == date(2026, 10, 2)


def test_each_tenant_wakes_up_in_its_own_timezone(salon, team, owing, sent):
    tokyo = Tenant.objects.create(name='Tokyo', slug='tokyo', timezone='Asia/Tokyo', addon_cobros=True)
    team(salon)
    team(tokyo)
    owing(salon)
    owing(tokyo)

    with clock(2026, 10, 2, 6, 0):  # 03:00 in Buenos Aires, 15:00 in Tokyo
        call_command('send_reminders')

    assert {n.recipient.tenant for n in digests()} == {tokyo}


def test_the_digest_push_says_who_owes_and_opens_clients_who_owe(salon, team, owing, sent):
    members = team(salon)
    owing(salon)
    PushSubscription.objects.create(
        user=members['owner'].user, endpoint='https://push.example.com/o', p256dh='k', auth='a',
    )

    with clock(2026, 10, 2, 8, 0):
        call_command('send_reminders')

    payload = json.loads(sent.call_args.kwargs['data'])
    assert payload['url'] == '/cobros?estado=vencido'
    # August, September and October started; Oct 1 + 9 days of grace is not
    # past yet, so two periods are overdue.
    assert payload['body'] == '1 cliente debe Gs. 500.000.'


def test_the_digest_lands_in_the_feed_even_without_push(salon, team, owing, settings):
    """Like the billing sweep, the in-app feed does not depend on VAPID keys:
    the bell is the channel for a device that never allowed push."""
    settings.VAPID_PRIVATE_KEY = ''
    team(salon)
    owing(salon)

    with clock(2026, 10, 2, 8, 0), pytest.raises(CommandError):
        call_command('send_reminders')

    assert digests().count() == 2
