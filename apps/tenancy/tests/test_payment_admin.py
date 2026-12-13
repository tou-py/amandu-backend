"""The admin pages that register what a business paid."""
from datetime import timedelta

import pytest
from django.core import mail
from django.urls import reverse
from django.utils import timezone

from apps.accounts.models import Membership
from apps.commons.dates import add_months
from apps.tenancy.models import Tenant
from apps.tenancy.payments import register_payment

pytestmark = pytest.mark.django_db


@pytest.fixture
def studio():
    return Tenant.objects.create(
        name='Studio', slug='studio', paid_until=timezone.localdate() - timedelta(days=9),
        status=Tenant.Status.SUSPENDED,
    )


def page(studio, months=1):
    return reverse('admin:tenancy_tenant_register_payment', args=[studio.pk]) + f'?months={months}'


def filled(admin_client, url, **changes):
    """The form as the browser would send it back, with what the person changed."""
    form = admin_client.get(url).context['form']
    return {name: form[name].value() or '' for name in form.fields} | changes


@pytest.mark.parametrize('months', [1, 3, 6])
def test_the_page_suggests_the_total_and_registers_it(admin_client, admin_user, studio, months):
    data = filled(admin_client, page(studio, months), reference='TRX-9')

    assert admin_client.post(page(studio, months), data).status_code == 302

    payment = studio.kyo_payments.get()
    assert (payment.amount, payment.months, payment.reference) == (100_000 * months, months, 'TRX-9')
    assert payment.recorded_by == admin_user
    studio.refresh_from_db()
    assert studio.paid_until == add_months(timezone.localdate(), months)
    assert studio.status == Tenant.Status.ACTIVE


@pytest.mark.parametrize('changes', [
    {'amount': '0'}, {'amount': ''}, {'amount': '150.5'}, {'amount': '-5'},
    {'paid_on': timezone.localdate() + timedelta(days=2)},
])
def test_a_wrong_amount_or_date_registers_nothing(admin_client, studio, changes):
    response = admin_client.post(page(studio), filled(admin_client, page(studio), **changes))

    assert response.status_code == 200 and response.context['form'].errors
    assert not studio.kyo_payments.exists()


@pytest.mark.parametrize('months', [1, 0])
def test_sending_the_same_page_twice_registers_one_payment(admin_client, studio, months):
    data = filled(admin_client, page(studio, months), amount='100.000')

    admin_client.post(page(studio, months), data)
    again = admin_client.post(page(studio, months), data)

    assert 'changed since' in str(again.context['form'].non_field_errors())
    assert studio.kyo_payments.count() == 1


def test_only_who_may_edit_a_business_registers_its_payments(client, django_user_model, studio):
    client.force_login(django_user_model.objects.create_user('x@example.com', 'pw', is_staff=True))

    assert client.get(page(studio)).status_code == 403


def test_an_unknown_number_of_months_is_refused(admin_client, studio):
    assert admin_client.get(page(studio, 40)).status_code == 404


@pytest.fixture
def payment(studio, django_user_model):
    owner = django_user_model.objects.create_user('ana@example.com', 'pw')
    Membership.objects.create(tenant=studio, user=owner, role=Membership.Role.OWNER)
    return register_payment(studio, months=1, amount=100_000, paid_on=timezone.localdate())


def refund_url(payment):
    return reverse('admin:tenancy_kyopayment_refund', args=[payment.pk])


def test_the_refund_page_rewinds_the_account_and_tells_the_owner(admin_client, admin_user, studio, payment):
    detail = admin_client.get(reverse('admin:tenancy_kyopayment_change', args=[payment.pk]))
    assert refund_url(payment) in detail.content.decode()

    admin_client.post(refund_url(payment), filled(admin_client, refund_url(payment), reference='DEV-1'))

    payment.refresh_from_db()
    studio.refresh_from_db()
    assert (payment.refund_amount, payment.refunded_by) == (100_000, admin_user)
    assert studio.paid_until == payment.paid_until_before
    assert mail.outbox[-1].to == ['ana@example.com']
    assert 'Gs. 100.000' in mail.outbox[-1].subject and 'DEV-1' in mail.outbox[-1].body


def test_a_refused_refund_says_why_and_mails_nobody(admin_client, payment):
    data = filled(admin_client, refund_url(payment), amount='50.000')

    response = admin_client.post(refund_url(payment), data)

    assert 'whole payment' in str(response.context['form'].non_field_errors())
    payment.refresh_from_db()
    assert payment.refunded_on is None and not mail.outbox


def test_a_mail_server_down_does_not_undo_the_refund(admin_client, payment, monkeypatch):
    def down(*args, **kwargs):
        raise OSError('refused')
    monkeypatch.setattr('apps.accounts.emails.send_mail', down)

    response = admin_client.post(refund_url(payment), filled(admin_client, refund_url(payment)), follow=True)

    payment.refresh_from_db()
    assert payment.refunded_on
    assert 'Tell the owner yourself' in response.content.decode()


def test_seeing_payments_is_not_enough_to_refund(client, django_user_model, payment):
    from django.contrib.auth.models import Permission
    viewer = django_user_model.objects.create_user('v@example.com', 'pw', is_staff=True)
    viewer.user_permissions.add(Permission.objects.get(codename='view_kyopayment'))
    client.force_login(viewer)

    assert client.get(refund_url(payment)).status_code == 403
