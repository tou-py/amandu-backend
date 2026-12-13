"""The admin where Kyo is run from: the list of businesses, one business, and the home."""
import pytest
from django.urls import reverse

from apps.tenancy.models import Tenant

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
