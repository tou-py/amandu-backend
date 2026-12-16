from datetime import date, datetime, timedelta
from zoneinfo import ZoneInfo

import pytest
from django.db import connection
from django.test.utils import CaptureQueriesContext
from django.urls import reverse
from django.utils import timezone

from apps.accounts.models import Membership, Notification
from apps.commons.tests.helpers import api
from apps.scheduling.models import Appointment, AppointmentSeries, Client, Service
from apps.tenancy.models import Tenant

LIST_URL = reverse('scheduling:appointmentseries-list')

# Chile still observes DST, and its spring transition falls on 2026-09-06: a
# Monday class at 07:00 is UTC-4 before it and UTC-3 after. That is exactly the
# case the roadmap flags as where recurring series break.
SANTIAGO = ZoneInfo('America/Santiago')
FIRST_MONDAY = datetime(2026, 8, 31, 7, 0, tzinfo=SANTIAGO)


def action_url(appointment, name):
    return reverse(f'scheduling:appointment-{name}', args=[appointment.pk])


@pytest.fixture
def studio(db):
    return Tenant.objects.create(
        name='Pilates', slug='pilates', country='CL', timezone='America/Santiago'
    )


@pytest.fixture
def other_studio(db):
    return Tenant.objects.create(name='Otro', slug='otro', country='CL')


@pytest.fixture
def receptionist(db, django_user_model, studio):
    user = django_user_model.objects.create_user(email='r@example.com', password='pw')
    Membership.objects.create(user=user, tenant=studio, role=Membership.Role.COORDINATOR)
    return user


@pytest.fixture
def teacher(db, django_user_model, studio):
    user = django_user_model.objects.create_user(email='t@example.com', password='pw')
    return Membership.objects.create(user=user, tenant=studio, attends_appointments=True)


@pytest.fixture
def reformer(db, studio):
    return Service.objects.create(
        tenant=studio, name='Reformer', duration=timedelta(minutes=60)
    )


@pytest.fixture
def ada(db, studio):
    return Client.objects.create(tenant=studio, name='Ada')


def payload(teacher, reformer, ada, **overrides):
    body = {
        'professional': teacher.pk,
        'service': reformer.pk,
        'clients': [str(ada.pk)],
        'start': FIRST_MONDAY.isoformat(),
        'frequency': 'weekly',
        'interval': 1,
        'weekdays': [],
        'until': '2026-09-21',
    }
    body.update(overrides)
    return body


def local(appointment):
    return appointment.start.astimezone(SANTIAGO)


# --- booking the arrangement -------------------------------------------------

def test_a_series_books_every_occurrence_and_links_them(
    receptionist, studio, teacher, reformer, ada
):
    res = api(receptionist, studio).post(
        LIST_URL, payload(teacher, reformer, ada), format='json'
    )

    assert res.status_code == 201
    assert len(res.data['appointments']) == 4
    series = AppointmentSeries.objects.get()
    assert series.tenant == studio
    assert series.appointments.count() == 4
    # The roster travels to each one; a class of one is still a class.
    assert all(a.client_links.count() == 1 for a in series.appointments.all())


def test_a_longer_series_costs_only_the_writes_of_its_extra_turns(
    receptionist, studio, teacher, reformer, ada
):
    """
    Each extra turn is a savepoint, its row and its roster: four queries,
    whoever is on it. Rendering the answer must not add a query per turn or per
    attendee -- it once rendered every turn twice, the first time bare, and a
    20-week class of four took 1355 queries.
    """
    roster = [str(ada.pk)] + [
        str(Client.objects.create(tenant=studio, name=name).pk) for name in ('B', 'C', 'D')
    ]
    caller = api(receptionist, studio)

    def queries(hour, until):
        start = FIRST_MONDAY.replace(hour=hour).isoformat()
        body = payload(teacher, reformer, ada, start=start, until=until, clients=roster)
        with CaptureQueriesContext(connection) as ctx:
            assert caller.post(LIST_URL, body, format='json').status_code == 201
        return len(ctx)

    four = queries(7, '2026-09-21')
    eight = queries(9, '2026-10-19')
    assert eight - four <= 4 * 4


def test_opening_a_series_costs_the_same_however_long_it_is(
    receptionist, studio, teacher, reformer, ada
):
    roster = [str(ada.pk), str(Client.objects.create(tenant=studio, name='B').pk)]
    caller = api(receptionist, studio)

    def queries(hour, until):
        start = FIRST_MONDAY.replace(hour=hour).isoformat()
        body = payload(teacher, reformer, ada, start=start, until=until, clients=roster)
        series = caller.post(LIST_URL, body, format='json').data['id']
        with CaptureQueriesContext(connection) as ctx:
            assert caller.get(f'{LIST_URL}{series}/').status_code == 200
        return len(ctx)

    # A first run gives the roster a history, so billing's nested prefetches
    # (they only fire when the level above found rows) run for both compared.
    queries(7, '2026-09-21')
    assert queries(9, '2026-10-19') == queries(11, '2026-11-30')


def test_the_wall_clock_time_survives_a_dst_transition(
    receptionist, studio, teacher, reformer, ada
):
    """
    Every occurrence is 07:00 for the person walking in, whatever the offset was
    that week. Adding seven days to a UTC instant would keep the instant and move
    the class, which is the bug this whole design exists to avoid.
    """
    res = api(receptionist, studio).post(
        LIST_URL, payload(teacher, reformer, ada), format='json'
    )

    assert res.status_code == 201
    booked = list(Appointment.objects.order_by('start'))
    assert [local(a).strftime('%H:%M') for a in booked] == ['07:00'] * 4
    # And the proof it is not a coincidence: the UTC instants are NOT a week
    # apart across the transition.
    assert [local(a).utcoffset() for a in booked[:2]] == [
        timedelta(hours=-4), timedelta(hours=-3),
    ]
    assert booked[1].start - booked[0].start == timedelta(days=7, hours=-1)


def test_two_weekdays_land_in_one_series(receptionist, studio, teacher, reformer, ada):
    res = api(receptionist, studio).post(
        LIST_URL,
        payload(teacher, reformer, ada, weekdays=[0, 2], until='2026-09-09'),
        format='json',
    )

    assert res.status_code == 201
    days = [local(a).date() for a in Appointment.objects.order_by('start')]
    assert days == [
        date(2026, 8, 31), date(2026, 9, 2), date(2026, 9, 7), date(2026, 9, 9),
    ]


def test_a_clash_skips_that_date_and_names_it(receptionist, studio, teacher, reformer, ada):
    """
    One busy Monday is not a reason to abandon a term. The receptionist is told
    which day to look at.
    """
    taken = datetime(2026, 9, 7, 7, 30, tzinfo=SANTIAGO)
    Appointment.objects.create(
        tenant=studio, professional=teacher, service=reformer,
        start=taken, end=taken + reformer.duration,
    )

    res = api(receptionist, studio).post(
        LIST_URL, payload(teacher, reformer, ada), format='json'
    )

    assert res.status_code == 201
    assert res.data['skipped'] == ['2026-09-07']
    assert len(res.data['appointments']) == 3


def test_a_series_that_clashes_everywhere_is_refused_outright(
    receptionist, studio, teacher, reformer, ada
):
    """
    An empty arrangement is not a success anybody would read.

    Every blocker is at 07:30, half over the class and half not: a real clash,
    the one shape an enrolment can never absorb. On the hour it would be the
    same class and the series would join it instead.
    """
    for day in (31, 7, 14, 21):
        month = 8 if day == 31 else 9
        when = datetime(2026, month, day, 7, 30, tzinfo=SANTIAGO)
        Appointment.objects.create(
            tenant=studio, professional=teacher, service=reformer,
            start=when, end=when + reformer.duration,
        )

    res = api(receptionist, studio).post(
        LIST_URL, payload(teacher, reformer, ada), format='json'
    )

    assert res.status_code == 400
    assert AppointmentSeries.objects.count() == 0


def test_a_series_ending_before_it_starts_is_refused(
    receptionist, studio, teacher, reformer, ada
):
    res = api(receptionist, studio).post(
        LIST_URL, payload(teacher, reformer, ada, until='2026-08-01'), format='json'
    )

    assert res.status_code == 400
    assert 'until' in res.data


def test_a_run_too_long_to_book_is_refused_rather_than_silently_cut(
    receptionist, studio, teacher, reformer, ada
):
    res = api(receptionist, studio).post(
        LIST_URL, payload(teacher, reformer, ada, until='2099-01-01'), format='json'
    )

    assert res.status_code == 400
    assert 'until' in res.data
    assert Appointment.objects.count() == 0


def test_staff_cannot_book_a_series_for_somebody_else(
    db, django_user_model, studio, teacher, reformer, ada
):
    """Same rule as a single booking, which is why it lives in one place."""
    user = django_user_model.objects.create_user(email='s@example.com', password='pw')
    Membership.objects.create(user=user, tenant=studio, attends_appointments=True)

    res = api(user, studio).post(LIST_URL, payload(teacher, reformer, ada), format='json')

    assert res.status_code == 400


def test_another_tenants_series_is_not_listed(receptionist, studio, other_studio):
    AppointmentSeries.objects.create(tenant=other_studio, until=date(2026, 12, 1))

    res = api(receptionist, studio).get(LIST_URL)

    assert res.status_code == 200
    assert res.data['results'] == []


# --- an occurrence that changes does not break the arrangement ---------------

def test_cancelling_one_occurrence_leaves_the_rest_alone(
    receptionist, studio, teacher, reformer, ada
):
    """The roadmap's hard requirement, and it is free: they are separate rows."""
    http = api(receptionist, studio)
    http.post(LIST_URL, payload(teacher, reformer, ada), format='json')
    second = Appointment.objects.order_by('start')[1]

    res = http.post(action_url(second, 'cancel'), {}, format='json')

    assert res.status_code == 200
    statuses = [a.status for a in Appointment.objects.order_by('start')]
    assert statuses == ['scheduled', 'cancelled', 'scheduled', 'scheduled']


def test_moving_one_occurrence_leaves_the_rest_alone(
    receptionist, studio, teacher, reformer, ada
):
    http = api(receptionist, studio)
    http.post(LIST_URL, payload(teacher, reformer, ada), format='json')
    second = Appointment.objects.order_by('start')[1]
    moved_to = datetime(2026, 9, 8, 18, 0, tzinfo=SANTIAGO)

    res = http.patch(
        reverse('scheduling:appointment-detail', args=[second.pk]),
        {'start': moved_to.isoformat()},
        format='json',
    )

    assert res.status_code == 200
    second.refresh_from_db()
    assert local(second) == moved_to
    assert second.series_id is not None, 'it is still part of the arrangement'
    assert Appointment.objects.filter(status='scheduled').count() == 4


# --- this one and the following ----------------------------------------------

def test_cancelling_the_rest_ends_the_run_from_here(receptionist, studio, teacher, reformer, ada):
    http = api(receptionist, studio)
    http.post(LIST_URL, payload(teacher, reformer, ada), format='json')
    third = Appointment.objects.order_by('start')[2]

    res = http.post(action_url(third, 'cancel'), {'reason': 'Se dio de baja', 'scope': 'following'}, format='json')

    assert res.status_code == 200
    assert res.data['status'] == 'cancelled'
    statuses = [a.status for a in Appointment.objects.order_by('start')]
    assert statuses == ['scheduled', 'scheduled', 'cancelled', 'cancelled']
    assert Appointment.objects.filter(status='cancelled').first().cancellation_reason == 'Se dio de baja'


def test_cancelling_the_rest_tells_the_professional_once(
    receptionist, studio, teacher, reformer, ada
):
    """Forty rows saying the same thing is a bell nobody opens again."""
    http = api(receptionist, studio)
    http.post(LIST_URL, payload(teacher, reformer, ada), format='json')
    first = Appointment.objects.order_by('start')[0]

    http.post(action_url(first, 'cancel'), {'scope': 'following'}, format='json')

    assert Notification.objects.filter(verb=Notification.Verb.APPOINTMENT_CANCELLED).count() == 1
    # Booking the run was news too, and also told once.
    assert Notification.objects.filter(verb=Notification.Verb.APPOINTMENT_BOOKED).count() == 1


def test_reschedule_following_tells_the_professional_once(
    receptionist, studio, teacher, reformer, ada
):
    http = api(receptionist, studio)
    http.post(LIST_URL, payload(teacher, reformer, ada), format='json')
    first = Appointment.objects.order_by('start')[0]

    http.post(action_url(first, 'reschedule-following'), {'time': '09:00'}, format='json')

    assert Notification.objects.filter(verb=Notification.Verb.APPOINTMENT_RESCHEDULED).count() == 1


def test_cancelling_the_rest_needs_a_series(receptionist, studio, teacher, reformer):
    lone = Appointment.objects.create(
        tenant=studio, professional=teacher, service=reformer,
        start=FIRST_MONDAY, end=FIRST_MONDAY + reformer.duration,
    )

    res = api(receptionist, studio).post(action_url(lone, 'cancel'), {'scope': 'following'}, format='json')

    assert res.status_code == 400


def test_reschedule_following_moves_the_hour_and_keeps_each_date(
    receptionist, studio, teacher, reformer, ada
):
    http = api(receptionist, studio)
    http.post(LIST_URL, payload(teacher, reformer, ada), format='json')
    second = Appointment.objects.order_by('start')[1]

    res = http.post(action_url(second, 'reschedule-following'), {'time': '19:30'}, format='json')

    assert res.status_code == 200
    booked = list(Appointment.objects.order_by('start'))
    assert [local(a).strftime('%d %H:%M') for a in booked] == [
        '31 07:00',  # before the pivot, untouched
        '07 19:30', '14 19:30', '21 19:30',
    ]


def test_reschedule_following_keeps_the_local_hour_across_dst(
    receptionist, studio, teacher, reformer, ada
):
    """
    The pivot is before the transition and the rest after it. Every moved
    occurrence must read 19:30 locally, not 18:30 for the ones on the far side.
    """
    http = api(receptionist, studio)
    http.post(LIST_URL, payload(teacher, reformer, ada), format='json')
    first = Appointment.objects.order_by('start')[0]

    http.post(action_url(first, 'reschedule-following'), {'time': '19:30'}, format='json')

    assert {local(a).strftime('%H:%M') for a in Appointment.objects.all()} == {'19:30'}


def test_reschedule_following_leaves_a_clashing_occurrence_where_it_was(
    receptionist, studio, teacher, reformer, ada
):
    http = api(receptionist, studio)
    http.post(LIST_URL, payload(teacher, reformer, ada), format='json')
    blocked = datetime(2026, 9, 14, 19, 30, tzinfo=SANTIAGO)
    Appointment.objects.create(
        tenant=studio, professional=teacher, service=reformer,
        start=blocked, end=blocked + reformer.duration,
    )
    first = Appointment.objects.order_by('start')[0]

    res = http.post(action_url(first, 'reschedule-following'), {'time': '19:30'}, format='json')

    assert res.status_code == 200
    assert res.data['skipped'] == ['2026-09-14']
    stayed = Appointment.objects.filter(series__isnull=False).order_by('start')[2]
    assert local(stayed).strftime('%H:%M') == '07:00'


def test_reschedule_following_marks_every_occurrence_it_moved(
    receptionist, studio, teacher, reformer, ada
):
    http = api(receptionist, studio)
    http.post(LIST_URL, payload(teacher, reformer, ada), format='json')
    booked = list(Appointment.objects.order_by('start'))
    second = booked[1]
    was_at = {a.pk: a.start for a in booked}

    http.post(action_url(second, 'reschedule-following'), {'time': '19:30'}, format='json')

    moved = list(Appointment.objects.order_by('start'))
    assert moved[0].rescheduled_from is None  # before the pivot, never touched
    assert [a.rescheduled_from for a in moved[1:]] == [was_at[a.pk] for a in moved[1:]]


def test_reschedule_following_can_hand_the_run_to_someone_else(
    db, django_user_model, receptionist, studio, teacher, reformer, ada
):
    cover = Membership.objects.create(
        user=django_user_model.objects.create_user(email='c@example.com', password='pw'),
        tenant=studio,
        attends_appointments=True,
    )
    http = api(receptionist, studio)
    http.post(LIST_URL, payload(teacher, reformer, ada), format='json')
    second = Appointment.objects.order_by('start')[1]

    res = http.post(
        action_url(second, 'reschedule-following'),
        {'time': '07:00', 'professional': cover.pk},
        format='json',
    )

    assert res.status_code == 200
    handed = [a.professional_id for a in Appointment.objects.order_by('start')]
    assert handed == [teacher.pk, cover.pk, cover.pk, cover.pk]

def test_moving_a_run_puts_every_reminder_it_moved_back_in_the_queue(
    receptionist, studio, teacher, reformer, ada
):
    """
    The sharpest edge of the stamp, and the reason it is cleared at all: one
    POST moves a whole run, so an uncleared stamp would not lose one reminder
    but a term of them, on exactly the imminent dates where being wrong is
    worst. The occurrence before the pivot is untouched and must keep its own.
    """
    http = api(receptionist, studio)
    http.post(LIST_URL, payload(teacher, reformer, ada), format='json')
    booked = list(Appointment.objects.order_by('start'))
    sent = timezone.now()
    Appointment.objects.update(reminder_sent_at=sent)

    res = http.post(action_url(booked[1], 'reschedule-following'), {'time': '19:30'}, format='json')

    assert res.status_code == 200
    moved = list(Appointment.objects.order_by('start'))
    assert moved[0].reminder_sent_at == sent, 'the occurrence before the pivot never moved'
    assert [one.reminder_sent_at for one in moved[1:]] == [None, None, None]


# --- enrolling in a class that already exists --------------------------------

@pytest.fixture
def bob(db, studio):
    return Client.objects.create(tenant=studio, name='Bob')


@pytest.fixture
def barre(db, studio):
    return Service.objects.create(
        tenant=studio, name='Barre', duration=timedelta(minutes=60)
    )


def book_series(receptionist, studio, teacher, reformer, client, **overrides):
    res = api(receptionist, studio).post(
        LIST_URL, payload(teacher, reformer, client, **overrides), format='json'
    )
    assert res.status_code == 201, res.data
    return AppointmentSeries.objects.get(pk=res.data['id'])


def test_a_second_client_enrols_in_the_class_instead_of_being_turned_away(
    receptionist, studio, teacher, reformer, ada, bob
):
    """
    A recurring slot in a group business is ONE class. Bob wanting Ada's Monday
    is not a double booking, it is the second person on the mat.
    """
    book_series(receptionist, studio, teacher, reformer, ada)

    res = api(receptionist, studio).post(
        LIST_URL, payload(teacher, reformer, bob), format='json'
    )

    assert res.status_code == 201
    assert res.data['skipped'] == []
    assert res.data['joined'] == [
        '2026-08-31', '2026-09-07', '2026-09-14', '2026-09-21',
    ]
    assert len(res.data['appointments']) == 4
    # Nothing new in the diary, and Bob on the mat of every existing class.
    assert Appointment.objects.count() == 4
    assert all(a.client_links.count() == 2 for a in Appointment.objects.all())


def test_a_joined_class_keeps_its_own_series_and_the_roster_carries_the_new_one(
    receptionist, studio, teacher, reformer, ada, bob
):
    """
    The appointment belongs to whoever booked it; only the roster row belongs to
    the enrolment. Which is why the enrolment needs a series of its own -- the
    appointment's column is already answering somebody else's question.
    """
    ada_series = book_series(receptionist, studio, teacher, reformer, ada)

    res = api(receptionist, studio).post(
        LIST_URL, payload(teacher, reformer, bob), format='json'
    )
    bob_series = AppointmentSeries.objects.get(pk=res.data['id'])

    assert list(bob_series.appointments.all()) == []
    assert ada_series.appointments.count() == 4
    assert bob_series.enrolments.count() == 4
    assert {link.client for link in bob_series.enrolments.all()} == {bob}
    assert {link.client for link in ada_series.enrolments.all()} == {ada}


def test_a_full_class_is_skipped_rather_than_squeezed(
    receptionist, studio, teacher, reformer, ada, bob
):
    """The class's own ceiling wins: enrolling in a room never widens it."""
    ada_series = book_series(receptionist, studio, teacher, reformer, ada)
    full = ada_series.appointments.get(start=datetime(2026, 9, 7, 7, 0, tzinfo=SANTIAGO))
    full.capacity = 1
    full.save(update_fields=['capacity'])

    res = api(receptionist, studio).post(
        LIST_URL, payload(teacher, reformer, bob), format='json'
    )

    assert res.status_code == 201
    assert res.data['skipped'] == ['2026-09-07']
    assert res.data['joined'] == ['2026-08-31', '2026-09-14', '2026-09-21']
    full.refresh_from_db()
    assert full.capacity == 1
    assert [link.client for link in full.client_links.all()] == [ada]


def test_another_service_at_the_same_hour_is_a_clash_not_a_class(
    receptionist, studio, teacher, reformer, barre, ada, bob
):
    """Two different things cannot happen in the same room at once."""
    taken = datetime(2026, 9, 7, 7, 0, tzinfo=SANTIAGO)
    other = Appointment.objects.create(
        tenant=studio, professional=teacher, service=barre,
        start=taken, end=taken + barre.duration,
    )

    res = api(receptionist, studio).post(
        LIST_URL, payload(teacher, reformer, ada), format='json'
    )

    assert res.status_code == 201
    assert res.data['skipped'] == ['2026-09-07']
    assert res.data['joined'] == []
    assert other.client_links.count() == 0


def test_an_appointment_that_only_partly_overlaps_is_never_joined(
    receptionist, studio, teacher, reformer, ada
):
    """
    Half over the class is the appointment next door running long, not the class
    itself. Enrolling into it would put the client somewhere they never asked to
    be, at an hour that is not the one on their card.
    """
    taken = datetime(2026, 9, 7, 7, 30, tzinfo=SANTIAGO)
    overlapping = Appointment.objects.create(
        tenant=studio, professional=teacher, service=reformer,
        start=taken, end=taken + reformer.duration,
    )

    res = api(receptionist, studio).post(
        LIST_URL, payload(teacher, reformer, ada), format='json'
    )

    assert res.status_code == 201
    assert res.data['skipped'] == ['2026-09-07']
    assert res.data['joined'] == []
    assert overlapping.client_links.count() == 0


def test_a_cancelled_class_neither_blocks_the_hour_nor_absorbs_the_enrolment(
    receptionist, studio, teacher, reformer, ada, bob
):
    """A called-off class is not one anybody can still walk into."""
    when = datetime(2026, 9, 7, 7, 0, tzinfo=SANTIAGO)
    called_off = Appointment.objects.create(
        tenant=studio, professional=teacher, service=reformer,
        start=when, end=when + reformer.duration,
        status=Appointment.Status.CANCELLED,
    )

    res = api(receptionist, studio).post(
        LIST_URL, payload(teacher, reformer, ada), format='json'
    )

    assert res.status_code == 201
    assert res.data['skipped'] == []
    assert res.data['joined'] == []
    assert len(res.data['appointments']) == 4
    assert called_off.client_links.count() == 0


def test_a_series_that_joins_every_date_is_still_a_complete_success(
    receptionist, studio, teacher, reformer, ada, bob
):
    """
    Nothing created is not nothing done. The client is enrolled in every class
    they asked for, which is the entire point of asking.
    """
    book_series(receptionist, studio, teacher, reformer, ada)

    res = api(receptionist, studio).post(
        LIST_URL, payload(teacher, reformer, bob), format='json'
    )

    assert res.status_code == 201
    assert AppointmentSeries.objects.count() == 2
    assert AppointmentSeries.objects.get(pk=res.data['id']).enrolments.count() == 4


def test_enrolling_somebody_already_in_the_class_does_not_duplicate_them(
    receptionist, studio, teacher, reformer, ada
):
    """
    The end state asked for already holds, so the join succeeded. Inserting Ada
    twice would only break the roster's unique constraint and take the other
    dates down with it.
    """
    book_series(receptionist, studio, teacher, reformer, ada)

    res = api(receptionist, studio).post(
        LIST_URL, payload(teacher, reformer, ada), format='json'
    )

    assert res.status_code == 201
    assert res.data['skipped'] == []
    assert len(res.data['joined']) == 4
    assert all(a.client_links.count() == 1 for a in Appointment.objects.all())


def test_reschedule_following_leaves_a_marked_occurrence_where_it_was(
    receptionist, studio, teacher, reformer, ada
):
    """A turn with attendance marked already happened where it says it did."""
    http = api(receptionist, studio)
    http.post(LIST_URL, payload(teacher, reformer, ada), format='json')
    first = Appointment.objects.order_by('start')[0]
    first.client_links.update(attendance='attended')

    res = http.post(action_url(first, 'reschedule-following'), {'time': '19:30'}, format='json')

    assert res.status_code == 200
    assert res.data['skipped'] == [local(first).date().isoformat()]
    first.refresh_from_db()
    assert local(first).strftime('%H:%M') == '07:00'


def test_cancelling_the_rest_leaves_a_marked_occurrence_standing(
    receptionist, studio, teacher, reformer, ada
):
    http = api(receptionist, studio)
    http.post(LIST_URL, payload(teacher, reformer, ada), format='json')
    first, second = Appointment.objects.order_by('start')[:2]
    first.client_links.update(attendance='attended')

    res = http.post(action_url(first, 'cancel'), {'scope': 'following'}, format='json')

    assert res.status_code == 200
    first.refresh_from_db()
    second.refresh_from_db()
    assert first.status == Appointment.Status.SCHEDULED
    assert second.status == Appointment.Status.CANCELLED


# --- the roster, this one and the following ----------------------------------

def _rosters():
    return [sorted(c.name for c in a.clients.all()) for a in Appointment.objects.order_by('start')]


def test_roster_following_adds_a_client_to_the_rest_of_the_term(receptionist, studio, teacher, reformer, ada):
    bob = Client.objects.create(tenant=studio, name='Bob')
    http = api(receptionist, studio)
    http.post(LIST_URL, payload(teacher, reformer, ada, capacity=2), format='json')
    second = Appointment.objects.order_by('start')[1]

    res = http.post(action_url(second, 'roster-following'), {'add': [str(bob.pk)]}, format='json')

    assert res.status_code == 200
    assert (len(res.data['appointments']), res.data['skipped']) == (3, [])
    assert _rosters() == [['Ada'], ['Ada', 'Bob'], ['Ada', 'Bob'], ['Ada', 'Bob']]
    told = Notification.objects.get(verb=Notification.Verb.APPOINTMENT_UPDATED)
    assert (told.recipient, told.detail) == (teacher, 'agregó a Bob')


def test_roster_following_takes_a_client_off_and_skips_what_does_not_fit(
    receptionist, studio, teacher, reformer, ada
):
    """A full class is left as it is, and so is one the client would leave empty:
    that is a cancellation, with its own button."""
    bob = Client.objects.create(tenant=studio, name='Bob')
    eve = Client.objects.create(tenant=studio, name='Eve')
    http = api(receptionist, studio)
    http.post(LIST_URL, payload(teacher, reformer, ada, capacity=2), format='json')
    first, second, third, fourth = Appointment.objects.order_by('start')
    http.patch(reverse('scheduling:appointment-detail', args=[third.pk]), {'clients': [str(ada.pk), str(eve.pk)]}, format='json')

    added = http.post(action_url(second, 'roster-following'), {'add': [str(bob.pk)]}, format='json')
    removed = http.post(action_url(first, 'roster-following'), {'remove': [str(ada.pk)]}, format='json')

    assert added.data['skipped'] == ['2026-09-14']
    assert removed.data['skipped'] == ['2026-08-31']
    assert _rosters() == [['Ada'], ['Bob'], ['Eve'], ['Bob']]


def test_roster_following_needs_somebody_to_move(receptionist, studio, teacher, reformer, ada):
    http = api(receptionist, studio)
    http.post(LIST_URL, payload(teacher, reformer, ada), format='json')
    first = Appointment.objects.order_by('start')[0]

    assert http.post(action_url(first, 'roster-following'), {}, format='json').status_code == 400


def test_a_term_that_joins_a_class_tells_who_booked_that_class_who_came_in(
    django_user_model, studio, teacher, reformer, ada
):
    """The owner filled a class; a coordinator books a client's term into it.
    That is a roster change to the owner's class, not a turn of the teacher's
    own, and the owner has to hear the name."""
    owner = django_user_model.objects.create_user(email='nadia@example.com', password='pw')
    nadia = Membership.objects.create(user=owner, tenant=studio, role=Membership.Role.OWNER)
    coordinator = django_user_model.objects.create_user(email='carmen@example.com', password='pw')
    Membership.objects.create(user=coordinator, tenant=studio, role=Membership.Role.COORDINATOR)
    bob = Client.objects.create(tenant=studio, name='Bob')
    api(owner, studio).post(LIST_URL, payload(teacher, reformer, ada, capacity=3), format='json')

    res = api(coordinator, studio).post(LIST_URL, payload(teacher, reformer, bob), format='json')

    assert res.status_code == 201 and len(res.data['joined']) == 4
    assert set(Appointment.objects.values_list('created_by', flat=True)) == {nadia.pk}
    told = Notification.objects.get(recipient=nadia)
    assert (told.verb, told.detail) == (Notification.Verb.APPOINTMENT_UPDATED, 'agregó a Bob')
    verbs = list(Notification.objects.filter(recipient=teacher).order_by('created_at').values_list('verb', flat=True))
    assert verbs == [Notification.Verb.APPOINTMENT_BOOKED, Notification.Verb.APPOINTMENT_UPDATED]


# --- cancelling one client's term in a shared class ---------------------------

def roster(appointment):
    return {link.client.name for link in appointment.client_links.all()}


def test_a_joiner_cancelling_her_term_leaves_the_class_running(
    receptionist, studio, teacher, reformer, ada, bob
):
    """Bob leaving the Monday class is not the Monday class ending for Ada."""
    book_series(receptionist, studio, teacher, reformer, ada)
    book_series(receptionist, studio, teacher, reformer, bob)
    second = Appointment.objects.order_by('start')[1]

    res = api(receptionist, studio).post(
        action_url(second, 'cancel'), {'clients': [str(bob.pk)], 'scope': 'following'}, format='json'
    )

    assert res.status_code == 200
    turns = list(Appointment.objects.order_by('start'))
    assert [one.status for one in turns] == ['scheduled'] * 4
    assert [roster(one) for one in turns] == [{'Ada', 'Bob'}, {'Ada'}, {'Ada'}, {'Ada'}]
    assert Notification.objects.filter(
        verb=Notification.Verb.APPOINTMENT_UPDATED, detail='quitó a Bob'
    ).exists()


def test_the_owner_cancelling_her_term_leaves_the_others_in_class(
    receptionist, studio, teacher, reformer, ada, bob
):
    book_series(receptionist, studio, teacher, reformer, ada)
    book_series(receptionist, studio, teacher, reformer, bob)
    first = Appointment.objects.order_by('start')[0]

    api(receptionist, studio).post(action_url(first, 'cancel'), {'clients': [str(ada.pk)], 'scope': 'following'}, format='json')

    turns = list(Appointment.objects.order_by('start'))
    assert [one.status for one in turns] == ['scheduled'] * 4
    assert [roster(one) for one in turns] == [{'Bob'}] * 4


def test_a_turn_left_empty_by_the_last_client_is_cancelled(
    receptionist, studio, teacher, reformer, ada, bob
):
    book_series(receptionist, studio, teacher, reformer, ada)
    book_series(receptionist, studio, teacher, reformer, bob, until='2026-09-07')
    third = Appointment.objects.order_by('start')[2]

    api(receptionist, studio).post(action_url(third, 'cancel'), {'clients': [str(ada.pk)], 'scope': 'following'}, format='json')

    statuses = [one.status for one in Appointment.objects.order_by('start')]
    assert statuses == ['scheduled', 'scheduled', 'cancelled', 'cancelled']


# --- a time per day -----------------------------------------------------------

def test_each_weekday_keeps_its_own_time_across_dst(receptionist, studio, teacher, reformer, ada):
    """Monday at seven, Wednesday at six in the evening, either side of 2026-09-06."""
    res = api(receptionist, studio).post(
        LIST_URL,
        payload(teacher, reformer, ada, weekdays=[0, 2], times={'0': '07:00', '2': '18:00'}, until='2026-09-09'),
        format='json',
    )

    assert res.status_code == 201, res.data
    assert res.data['times'] == {'0': '07:00', '2': '18:00'}
    starts = [local(one).strftime('%a %d %H:%M') for one in Appointment.objects.order_by('start')]
    assert starts == ['Mon 31 07:00', 'Wed 02 18:00', 'Mon 07 07:00', 'Wed 09 18:00']


def test_cancelling_the_term_reaches_every_day_of_it(receptionist, studio, teacher, reformer, ada):
    """One arrangement, one decision: leaving it reaches the Wednesdays too."""
    http = api(receptionist, studio)
    http.post(
        LIST_URL, payload(teacher, reformer, ada, weekdays=[0, 2], times={'2': '18:00'}), format='json'
    )

    http.post(action_url(Appointment.objects.order_by('start')[0], 'cancel'), {'scope': 'following'}, format='json')

    assert not Appointment.objects.filter(status='scheduled').exists()


@pytest.mark.parametrize('times', [{'3': '18:00'}, {'0': '09:00'}, {'x': '18:00'}])
def test_a_time_needs_one_of_the_weekdays_and_agrees_with_the_start(
    receptionist, studio, teacher, reformer, ada, times
):
    res = api(receptionist, studio).post(
        LIST_URL, payload(teacher, reformer, ada, weekdays=[0, 2], times=times), format='json'
    )

    assert res.status_code == 400 and 'times' in res.data
    assert not AppointmentSeries.objects.exists()


def test_moving_a_day_of_a_per_day_series_leaves_the_other_days_at_their_time(
    receptionist, studio, teacher, reformer, ada
):
    """Monday's class changing hour says nothing about Wednesday's."""
    http = api(receptionist, studio)
    http.post(
        LIST_URL, payload(teacher, reformer, ada, weekdays=[0, 2], times={'2': '18:00'}), format='json'
    )
    monday = Appointment.objects.order_by('start')[2]

    res = http.post(action_url(monday, 'reschedule-following'), {'time': '09:00'}, format='json')

    assert res.status_code == 200
    starts = [local(one).strftime('%a %d %H:%M') for one in Appointment.objects.order_by('start')]
    assert starts == [
        'Mon 31 07:00', 'Wed 02 18:00', 'Mon 07 09:00', 'Wed 09 18:00',
        'Mon 14 09:00', 'Wed 16 18:00', 'Mon 21 09:00',
    ]


# --- scope: this turn, this weekday, every following turn ---------------------
#
# A Monday-and-Wednesday term is one series, but "she comes on Wednesdays now"
# and "she misses this Wednesday" are about one weekday, or one turn, of it.

def _week_term(receptionist, studio, teacher, reformer, *clients):
    """Mon 31, Wed 2, Mon 7, Wed 9, Mon 14, Wed 16, Mon 21, everybody in each."""
    res = api(receptionist, studio).post(
        LIST_URL,
        payload(teacher, reformer, clients[0], clients=[str(one.pk) for one in clients], weekdays=[0, 2], capacity=4),
        format='json',
    )
    assert res.status_code == 201, res.data
    return list(Appointment.objects.order_by('start'))


def _by_day(statuses=False):
    return [
        (local(one).strftime('%a %d'), one.status if statuses else sorted(roster(one)))
        for one in Appointment.objects.order_by('start')
    ]


def test_a_roster_change_can_reach_only_this_weekday(receptionist, studio, teacher, reformer, ada, bob):
    """Bob takes Ada's place on Wednesdays: the Mondays keep Ada and never see Bob."""
    luana = Client.objects.create(tenant=studio, name='Luana')
    turns = _week_term(receptionist, studio, teacher, reformer, ada, luana)

    res = api(receptionist, studio).post(
        action_url(turns[3], 'roster-following'),
        {'add': [str(bob.pk)], 'remove': [str(ada.pk)], 'scope': 'weekday'},
        format='json',
    )

    assert res.status_code == 200, res.data
    assert _by_day() == [
        ('Mon 31', ['Ada', 'Luana']), ('Wed 02', ['Ada', 'Luana']),
        ('Mon 07', ['Ada', 'Luana']), ('Wed 09', ['Bob', 'Luana']),
        ('Mon 14', ['Ada', 'Luana']), ('Wed 16', ['Bob', 'Luana']),
        ('Mon 21', ['Ada', 'Luana']),
    ]


def test_one_client_cancelling_leaves_the_turn_to_the_others(receptionist, studio, teacher, reformer, ada, bob):
    eve = Client.objects.create(tenant=studio, name='Eve')
    turns = _week_term(receptionist, studio, teacher, reformer, ada, bob, eve)

    res = api(receptionist, studio).post(
        action_url(turns[1], 'cancel'), {'clients': [str(eve.pk)]}, format='json'
    )

    assert res.status_code == 200, res.data
    assert res.data['status'] == 'scheduled'
    assert _by_day()[:3] == [
        ('Mon 31', ['Ada', 'Bob', 'Eve']), ('Wed 02', ['Ada', 'Bob']), ('Mon 07', ['Ada', 'Bob', 'Eve']),
    ]


def test_everybody_cancelling_cancels_the_turn(receptionist, studio, teacher, reformer, ada, bob):
    turns = _week_term(receptionist, studio, teacher, reformer, ada, bob)

    api(receptionist, studio).post(
        action_url(turns[1], 'cancel'), {'clients': [str(ada.pk), str(bob.pk)]}, format='json'
    )

    assert [status for _, status in _by_day(statuses=True)][:3] == ['scheduled', 'cancelled', 'scheduled']


def test_a_client_can_leave_only_the_wednesdays(receptionist, studio, teacher, reformer, ada, bob):
    turns = _week_term(receptionist, studio, teacher, reformer, ada, bob)

    res = api(receptionist, studio).post(
        action_url(turns[3], 'cancel'), {'clients': [str(bob.pk)], 'scope': 'weekday'}, format='json'
    )

    assert res.status_code == 200, res.data
    assert [names for day, names in _by_day() if day.startswith('Wed')] == [['Ada', 'Bob'], ['Ada'], ['Ada']]
    assert all(names == ['Ada', 'Bob'] for day, names in _by_day() if day.startswith('Mon'))


def test_everybody_leaving_the_wednesdays_cancels_only_those(receptionist, studio, teacher, reformer, ada, bob):
    turns = _week_term(receptionist, studio, teacher, reformer, ada, bob)

    api(receptionist, studio).post(action_url(turns[3], 'cancel'), {'scope': 'weekday'}, format='json')

    assert _by_day(statuses=True) == [
        ('Mon 31', 'scheduled'), ('Wed 02', 'scheduled'), ('Mon 07', 'scheduled'), ('Wed 09', 'cancelled'),
        ('Mon 14', 'scheduled'), ('Wed 16', 'cancelled'), ('Mon 21', 'scheduled'),
    ]


def test_a_client_can_leave_every_following_turn(receptionist, studio, teacher, reformer, ada, bob):
    turns = _week_term(receptionist, studio, teacher, reformer, ada, bob)

    api(receptionist, studio).post(
        action_url(turns[4], 'cancel'), {'clients': [str(ada.pk)], 'scope': 'following'}, format='json'
    )

    assert [names for _, names in _by_day()] == [['Ada', 'Bob']] * 4 + [['Bob']] * 3


def test_cancelling_somebody_not_in_the_turn_is_refused(receptionist, studio, teacher, reformer, ada, bob):
    turns = _week_term(receptionist, studio, teacher, reformer, ada)

    res = api(receptionist, studio).post(action_url(turns[0], 'cancel'), {'clients': [str(bob.pk)]}, format='json')

    assert res.status_code == 400 and 'clients' in res.data
