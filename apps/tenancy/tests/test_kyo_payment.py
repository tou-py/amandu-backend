"""What a business paid Kyo: the record, registering it and giving it back."""
from datetime import date

import pytest

from apps.tenancy.models import KyoPayment, Tenant

pytestmark = pytest.mark.django_db


def test_a_payment_outlives_its_tenant():
    studio = Tenant.objects.create(name='Studio', slug='studio')
    payment = KyoPayment.objects.create(
        tenant=studio, tenant_name=studio.name, amount=150_000, months=1, lines=[], paid_on=date(2026, 12, 1),
    )

    studio.delete()

    payment.refresh_from_db()
    assert (payment.tenant, payment.tenant_name, payment.amount) == (None, 'Studio', 150_000)
