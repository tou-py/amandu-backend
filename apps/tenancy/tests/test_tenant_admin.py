"""The admin where Kyo is run from: the list of businesses, one business, and the home."""
from datetime import timedelta

import pytest
from django.urls import reverse
from django.utils import timezone

from apps.tenancy import overview, pricing
from apps.tenancy.models import Tenant
from apps.tenancy.payments import register_payment

pytestmark = pytest.mark.django_db


def test_dropping_cobros_drops_caja_with_it(admin_client):
    """Caja needs Cobros in the database, so leaving it on was a 500."""
    studio = Tenant.objects.create(name='Studio', slug='studio', addon_cobros=True, addon_caja=True)
    url = reverse('admin:tenancy_tenant_change', args=[studio.pk])
    page = admin_client.get(url).context
    form = page['adminform'].form
    data = {name: form[name].value() for name in form.fields if form[name].value()}
    del data['addon_cobros']
    for inline in page['inline_admin_formsets']:
        prefix = inline.formset.prefix
        data |= {f'{prefix}-TOTAL_FORMS': 0, f'{prefix}-INITIAL_FORMS': 0}

    assert admin_client.post(url, data).status_code == 302

    studio.refresh_from_db()
    assert (studio.addon_cobros, studio.addon_caja) == (False, False)


@pytest.fixture
def businesses():
    """One of each, named after where it stands."""
    today = timezone.localdate()
    ahead = today + timedelta(days=20)
    rows = {
        'late': {'paid_until': today - timedelta(days=1)},
        'due': {'paid_until': today + timedelta(days=pricing.NOTICE_DAYS)},
        'trial': {'paid_until': ahead, 'trial_until': ahead},
        'paying': {'paid_until': ahead, 'trial_until': today - timedelta(days=30)},
        'courtesy': {},
        'suspended': {'paid_until': today - timedelta(days=9), 'status': Tenant.Status.SUSPENDED},
    }
    return {name: Tenant.objects.create(name=name, slug=name, **fields) for name, fields in rows.items()}


@pytest.mark.parametrize('chosen, expected', [
    ('late', {'late'}), ('due', {'due'}), ('trial', {'trial'}), ('paying', {'paying', 'due'}), ('courtesy', {'courtesy'}),
])
def test_the_list_filters_by_where_the_account_stands(admin_client, businesses, chosen, expected):
    page = admin_client.get(reverse('admin:tenancy_tenant_changelist'), {'account': chosen})

    assert {tenant.name for tenant in page.context['cl'].result_list} == expected


def test_the_filters_agree_with_the_billing_rules(businesses):
    today = timezone.localdate()
    filters = overview.standing_filters(today)
    states = {name: pricing.billing_state(tenant, today) for name, tenant in businesses.items()}

    for key, state in (('late', pricing.READ_ONLY), ('due', pricing.DUE)):
        assert {t.name for t in Tenant.objects.filter(filters[key])} == {n for n, s in states.items() if s == state}


def test_a_business_shows_its_payments(admin_client, businesses):
    payment = register_payment(
        businesses['late'], months=1, amount=100_000, paid_on=timezone.localdate(), reference='TRX-77',
    )

    html = admin_client.get(reverse('admin:tenancy_tenant_change', args=[payment.tenant_id])).content.decode()

    assert 'TRX-77' in html
    assert reverse('admin:tenancy_kyopayment_change', args=[payment.pk]) in html
