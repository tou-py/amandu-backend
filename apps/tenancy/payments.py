"""
What money reaching Kyo does to a business's account. The one place that moves
paid_until for a payment: the admin calls it today, a gateway would call the same.
"""
from django.db import transaction
from django.utils import timezone

from apps.accounts.models import Membership
from apps.commons.dates import add_months
from apps.tenancy import pricing
from apps.tenancy.models import KyoPayment, Tenant


@transaction.atomic
def register_payment(tenant, *, months, amount, paid_on, reference='', recorded_by=None) -> KyoPayment:
    """
    Record the money and extend the account by `months`, both or neither.

    Extending from today when the period already lapsed is a decision, not an
    oversight: a tenant who paid late does not owe us the days they spent
    locked out. Paying early, on the other hand, stacks on top of what is
    left, so nobody is punished for being punctual.

    Several months are counted from the original day in one step (add_months),
    never as one month chained N times: chaining from the 31st drifts to the
    28th and stays there.

    On a tenant with no paid_until this STARTS its clock from today: that is
    how a new paying tenant begins. So it is never for a founder or courtesy
    account -- leave those NULL and they never expire.

    `months=0` is money that bought nothing (a transfer sent twice): recorded so
    it can be returned, and the account does not move.
    """
    tenant = Tenant.objects.select_for_update().get(pk=tenant.pk)
    before = tenant.paid_until
    if months:
        today = timezone.localdate()
        tenant.paid_until = add_months(max(before or today, today), months)
        # Only ever lifts a suspension. A CLOSED tenant left the platform and
        # does not come back through a payment.
        if tenant.status == Tenant.Status.SUSPENDED:
            tenant.status = Tenant.Status.ACTIVE
        tenant.save(update_fields=['paid_until', 'status', 'updated_at'])
    return KyoPayment.objects.create(
        tenant=tenant,
        tenant_name=tenant.name,
        amount=amount,
        months=months,
        lines=pricing.monthly_lines(tenant, Membership.professionals_for(tenant).count()),
        paid_on=paid_on,
        reference=reference,
        paid_until_before=before,
        paid_until_after=tenant.paid_until,
        recorded_by=recorded_by,
    )
