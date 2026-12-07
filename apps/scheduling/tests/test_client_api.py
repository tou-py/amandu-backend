from datetime import datetime, timedelta

import pytest
from django.urls import reverse
from django.utils import timezone
from rest_framework.test import APIClient

from apps.accounts.models import Membership
from apps.scheduling.models import Appointment, AppointmentClient, Client
from apps.tenancy.models import Tenant

LIST_URL = reverse('scheduling:client-list')


def detail_url(client):
    return reverse('scheduling:client-detail', args=[client.pk])


def api(user=None, tenant=None):
    """Authenticated caller acting for a tenant, which is how every request arrives."""
    http = APIClient()
    if user is not None:
        http.force_authenticate(user=user)
    if tenant is not None:
        http.credentials(HTTP_X_TENANT_ID=str(tenant.pk))
    return http


@pytest.fixture
def receptionist(db, django_user_model, salon):
    user = django_user_model.objects.create_user(email='r@example.com', password='pw')
    Membership.objects.create(user=user, tenant=salon)
    return user


def test_create_assigns_the_tenant_from_the_request(receptionist, salon):
    res = api(receptionist, salon).post(
        LIST_URL, {'name': 'Ada', 'phone': '+541112345678'}, format='json'
    )

    assert res.status_code == 201
    assert Client.objects.get(name='Ada').tenant == salon


def test_tenant_cannot_be_set_from_the_payload(receptionist, salon, clinic):
    """editable=False keeps `tenant` out of the serializer, so this is silently ignored."""
    res = api(receptionist, salon).post(
        LIST_URL, {'name': 'Ada', 'tenant': clinic.pk}, format='json'
    )

    assert res.status_code == 201
    assert Client.objects.get(name='Ada').tenant == salon


def test_local_phone_is_normalised_with_the_tenant_region(receptionist, salon):
    """
    The whole point of storing E.164: typed the way a person dictates it, stored the
    way the uniqueness constraint can compare it.
    """
    res = api(receptionist, salon).post(
        LIST_URL, {'name': 'Ada', 'phone': '01112345678'}, format='json'
    )

    assert res.status_code == 201
    assert Client.objects.get(name='Ada').phone == '+541112345678'


def test_same_person_typed_two_ways_is_rejected_as_duplicate(receptionist, salon):
    http = api(receptionist, salon)
    http.post(LIST_URL, {'name': 'Ada', 'phone': '+54 11 1234-5678'}, format='json')

    res = http.post(LIST_URL, {'name': 'Ada Lovelace', 'phone': '01112345678'}, format='json')

    assert res.status_code == 400
    assert 'phone' in res.data


def test_a_mobile_and_its_landline_form_are_the_same_person(receptionist, salon):
    """
    E.164 storage alone does not catch this: `+54 11 2345-6789` is a Buenos Aires
    landline and `+54 9 11 2345-6789` a mobile, so both are valid, both store
    verbatim, and an equality lookup sees two unrelated strings. A receptionist
    who omits the mobile 9 was creating a second record for an existing client.
    """
    http = api(receptionist, salon)
    landline = http.post(LIST_URL, {'name': 'Ada', 'phone': '11 2345-6789'}, format='json')
    assert landline.status_code == 201
    assert Client.objects.get(name='Ada').phone == '+541123456789'

    res = http.post(
        LIST_URL, {'name': 'Ada otra vez', 'phone': '+54 9 11 2345-6789'}, format='json'
    )

    assert res.status_code == 400
    assert 'phone' in res.data
    assert Client.objects.count() == 1


def test_a_genuinely_different_number_is_still_allowed(receptionist, salon):
    """The guard must not collapse everything that ends alike into one person."""
    http = api(receptionist, salon)
    http.post(LIST_URL, {'name': 'Ada', 'phone': '11 2345-6789'}, format='json')

    res = http.post(LIST_URL, {'name': 'Grace', 'phone': '11 2345-6780'}, format='json')

    assert res.status_code == 201
    assert Client.objects.count() == 2


def test_a_client_keeps_its_own_phone_on_edit(receptionist, salon):
    """Its own row must not be read as a duplicate of itself."""
    http = api(receptionist, salon)
    created = http.post(LIST_URL, {'name': 'Ada', 'phone': '11 2345-6789'}, format='json')
    client = Client.objects.get(pk=created.data['id'])

    res = http.patch(detail_url(client), {'name': 'Ada Lovelace'}, format='json')

    assert res.status_code == 200
    assert Client.objects.get(pk=client.pk).name == 'Ada Lovelace'


def test_the_same_phone_may_exist_in_another_tenant(receptionist, salon, clinic):
    Membership.objects.create(user=receptionist, tenant=clinic)
    http = api(receptionist, salon)
    http.post(LIST_URL, {'name': 'Ada', 'phone': '+541112345678'}, format='json')

    res = api(receptionist, clinic).post(
        LIST_URL, {'name': 'Ada', 'phone': '+541112345678'}, format='json'
    )

    assert res.status_code == 201
    assert Client.objects.count() == 2


def test_many_clients_may_have_no_phone(receptionist, salon):
    """The constraint is partial: empty must not collide with empty."""
    http = api(receptionist, salon)

    first = http.post(LIST_URL, {'name': 'Ada'}, format='json')
    second = http.post(LIST_URL, {'name': 'Grace'}, format='json')

    assert (first.status_code, second.status_code) == (201, 201)


def test_invalid_phone_is_rejected(receptionist, salon):
    res = api(receptionist, salon).post(
        LIST_URL, {'name': 'Ada', 'phone': '123'}, format='json'
    )

    assert res.status_code == 400


def test_list_only_returns_the_active_tenants_clients(receptionist, salon, clinic):
    Client.objects.create(tenant=salon, name='Ada')
    Client.objects.create(tenant=clinic, name='Grace')

    res = api(receptionist, salon).get(LIST_URL)

    assert res.status_code == 200
    assert [c['name'] for c in res.data['results']] == ['Ada']


def test_a_client_of_another_tenant_is_not_reachable_by_id(receptionist, salon, clinic):
    """Holding a valid id from another tenant must be worth nothing."""
    foreign = Client.objects.create(tenant=clinic, name='Grace')

    res = api(receptionist, salon).get(detail_url(foreign))

    assert res.status_code == 404


def test_another_tenants_client_cannot_be_updated(receptionist, salon, clinic):
    foreign = Client.objects.create(tenant=clinic, name='Grace')

    res = api(receptionist, salon).patch(
        detail_url(foreign), {'name': 'Hacked'}, format='json'
    )

    assert res.status_code == 404
    foreign.refresh_from_db()
    assert foreign.name == 'Grace'


def test_authenticated_without_a_membership_gets_403(db, django_user_model, salon):
    outsider = django_user_model.objects.create_user(
        email='out@example.com', password='pw'
    )

    res = api(outsider, salon).get(LIST_URL)

    assert res.status_code == 403


def test_without_a_tenant_country_a_local_number_is_rejected(db, django_user_model):
    """
    Asserts the mechanism, not just the happy outcome: with no region there is
    nothing to resolve a local format against, so the number must arrive
    international. If this ever passes, the region is coming from somewhere global
    and every tenant is being parsed as the same country.
    """
    nowhere = Tenant.objects.create(name='Nowhere', slug='nowhere')
    user = django_user_model.objects.create_user(email='n@example.com', password='pw')
    Membership.objects.create(user=user, tenant=nowhere)
    http = api(user, nowhere)

    local = http.post(LIST_URL, {'name': 'Ada', 'phone': '01112345678'}, format='json')
    international = http.post(
        LIST_URL, {'name': 'Ada', 'phone': '+541112345678'}, format='json'
    )

    assert local.status_code == 400
    assert international.status_code == 201


# --- timeline ----------------------------------------------------------------

def timeline_url(client):
    return reverse('scheduling:client-timeline', args=[client.pk])


def book(salon, stylist, haircut, when, *clients, notes=''):
    appointment = Appointment.objects.create(
        tenant=salon,
        professional=stylist,
        service=haircut,
        start=when,
        end=when + haircut.duration,
        notes=notes,
    )
    for client in clients:
        AppointmentClient.objects.create(appointment=appointment, client=client)
    return appointment


def test_timeline_lists_the_clients_visits_newest_first(receptionist, salon, stylist, haircut):
    ada = Client.objects.create(tenant=salon, name='Ada')
    now = timezone.now().replace(microsecond=0)
    book(salon, stylist, haircut, now - timedelta(days=30), ada, notes='7.1 ash')
    book(salon, stylist, haircut, now + timedelta(days=2), ada)

    res = api(receptionist, salon).get(timeline_url(ada))

    assert res.status_code == 200
    visits = res.data['results']
    assert len(visits) == 2
    assert visits[0]['start'] > visits[1]['start']
    assert visits[1]['notes'] == '7.1 ash'
    assert visits[1]['service_name'] == 'Haircut'


def test_timeline_carries_this_clients_own_attendance(receptionist, salon, stylist, haircut):
    """A slot holding a group has one answer per person, not one for the booking."""
    ada = Client.objects.create(tenant=salon, name='Ada')
    grace = Client.objects.create(tenant=salon, name='Grace')
    appointment = book(salon, stylist, haircut, timezone.now() - timedelta(days=1), ada, grace)
    appointment.client_links.filter(client=grace).update(attendance='no_show')

    res = api(receptionist, salon).get(timeline_url(ada))

    assert [v['attendance'] for v in res.data['results']] == ['pending']


def test_timeline_shows_only_that_clients_visits(receptionist, salon, stylist, haircut):
    ada = Client.objects.create(tenant=salon, name='Ada')
    grace = Client.objects.create(tenant=salon, name='Grace')
    book(salon, stylist, haircut, timezone.now() - timedelta(days=1), grace)

    res = api(receptionist, salon).get(timeline_url(ada))

    assert res.data['results'] == []


def test_timeline_of_another_tenants_client_is_not_reachable(receptionist, salon, clinic):
    foreign = Client.objects.create(tenant=clinic, name='Grace')

    res = api(receptionist, salon).get(timeline_url(foreign))

    assert res.status_code == 404


# -- Deleting a client ---------------------------------------------------------


def member(django_user_model, tenant, role, email):
    user = django_user_model.objects.create_user(email=email, password='pw')
    Membership.objects.create(user=user, tenant=tenant, role=role)
    return user


@pytest.mark.parametrize('role', [Membership.Role.STAFF, Membership.Role.COORDINATOR])
def test_only_owner_or_admin_may_delete_a_client(db, django_user_model, salon, role):
    """Filing and editing is front-desk work; erasing a file is not."""
    ada = Client.objects.create(tenant=salon, name='Ada')
    caller = member(django_user_model, salon, role, 'x@example.com')

    res = api(caller, salon).delete(detail_url(ada))

    assert res.status_code == 403
    assert Client.objects.filter(pk=ada.pk).exists()


@pytest.mark.parametrize('role', [Membership.Role.OWNER, Membership.Role.ADMIN])
def test_an_unbooked_client_is_erased_and_frees_its_phone(db, django_user_model, salon, role):
    ada = Client.objects.create(tenant=salon, name='Ada', phone='+541112345678')
    caller = member(django_user_model, salon, role, 'x@example.com')

    res = api(caller, salon).delete(detail_url(ada))

    assert res.status_code == 204
    assert not Client.objects.filter(pk=ada.pk).exists()
    # The unique phone slot goes with the file, so the same person can be filed again.
    again = api(caller, salon).post(LIST_URL, {'name': 'Ada', 'phone': '+541112345678'}, format='json')
    assert again.status_code == 201


def test_a_cancelled_booking_still_keeps_the_client(db, django_user_model, salon, stylist, haircut):
    """Cancelled is history too: the timeline and no-show record still name them."""
    ada = Client.objects.create(tenant=salon, name='Ada')
    appointment = book(salon, stylist, haircut, timezone.now() - timedelta(days=3), ada)
    appointment.status = Appointment.Status.CANCELLED
    appointment.save(update_fields=['status'])
    owner = member(django_user_model, salon, Membership.Role.OWNER, 'o@example.com')

    res = api(owner, salon).delete(detail_url(ada))

    assert res.status_code == 409
    assert Client.objects.filter(pk=ada.pk).exists()


def test_another_tenants_client_cannot_be_deleted(db, django_user_model, salon, clinic):
    foreign = Client.objects.create(tenant=clinic, name='Grace')
    owner = member(django_user_model, salon, Membership.Role.OWNER, 'o@example.com')

    res = api(owner, salon).delete(detail_url(foreign))

    assert res.status_code == 404
    assert Client.objects.filter(pk=foreign.pk).exists()


def test_a_client_is_deactivated_and_back(receptionist, salon):
    ada = Client.objects.create(tenant=salon, name='Ada')

    res = api(receptionist, salon).patch(detail_url(ada), {'active': False}, format='json')
    assert res.status_code == 200
    assert res.data['active'] is False

    res = api(receptionist, salon).patch(detail_url(ada), {'active': True}, format='json')
    assert res.data['active'] is True


def test_a_client_on_a_running_plan_is_not_deactivated(receptionist, salon):
    from apps.scheduling.models import Plan, Subscription

    ada = Client.objects.create(tenant=salon, name='Ada')
    plan = Plan.objects.create(tenant=salon, name='Libre', price=1)
    Subscription.objects.create(tenant=salon, client=ada, plan=plan, start_date='2026-01-01')

    res = api(receptionist, salon).patch(detail_url(ada), {'active': False}, format='json')

    assert res.status_code == 409
    assert res.data['code'] == 'client_on_plan'
    ada.refresh_from_db()
    assert ada.active


def test_list_carries_each_clients_last_visit(receptionist, salon, stylist, haircut):
    """
    The last turno that happened: past, not cancelled, not a request nobody
    accepted, and not one they missed. Attendance left unmarked counts -- most
    turnos are never marked, and a regular would read as gone.
    """
    ada = Client.objects.create(tenant=salon, name='Ada')
    bea = Client.objects.create(tenant=salon, name='Bea')
    Client.objects.create(tenant=salon, name='Cleo')
    now = timezone.now().replace(microsecond=0)
    visited = now - timedelta(days=40)
    book(salon, stylist, haircut, visited, ada)
    book(salon, stylist, haircut, now - timedelta(days=30), ada).client_links.update(
        attendance=AppointmentClient.Attendance.NO_SHOW
    )
    cancelled = book(salon, stylist, haircut, now - timedelta(days=20), ada)
    Appointment.objects.filter(pk=cancelled.pk).update(status=Appointment.Status.CANCELLED)
    asked = book(salon, stylist, haircut, now - timedelta(days=10), ada)
    Appointment.objects.filter(pk=asked.pk).update(status=Appointment.Status.PENDING)
    book(salon, stylist, haircut, now + timedelta(days=2), ada, bea)

    res = api(receptionist, salon).get(LIST_URL)

    last = {row['name']: row['last_visit'] for row in res.data['results']}
    assert datetime.fromisoformat(last['Ada']) == visited
    assert last['Bea'] is None, 'a turno still ahead is not a visit'
    assert last['Cleo'] is None


def test_a_new_client_has_no_last_visit(receptionist, salon):
    res = api(receptionist, salon).post(LIST_URL, {'name': 'Ada'}, format='json')

    assert res.status_code == 201
    assert res.data['last_visit'] is None


def test_a_birth_date_is_filed_and_can_be_cleared(receptionist, salon):
    http = api(receptionist, salon)
    res = http.post(LIST_URL, {'name': 'Ada', 'birth_date': '1990-02-28'}, format='json')

    assert res.status_code == 201
    assert res.data['birth_date'] == '1990-02-28'
    ada = Client.objects.get(name='Ada')

    res = http.patch(detail_url(ada), {'birth_date': None}, format='json')

    assert res.status_code == 200
    ada.refresh_from_db()
    assert ada.birth_date is None
