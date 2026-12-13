"""Where every business stands with Kyo, for the admin's list and its home page."""
from datetime import timedelta

from django.db.models import Count, F, Q

from apps.accounts.models import Membership
from apps.tenancy import pricing
from apps.tenancy.models import KyoPayment, Tenant

# The same people Membership.professionals_for counts, for a whole list at once.
PROFESSIONALS = Count(
    'memberships',
    filter=Q(memberships__status=Membership.Status.ACTIVE, memberships__attends_appointments=True),
    distinct=True,
)


def month_total(tenant) -> int:
    """What one month costs a tenant annotated with `_professionals`."""
    return sum(line['amount'] for line in pricing.monthly_lines(tenant, tenant._professionals))


def standing(tenant, today) -> str:
    """One line on where they are, in the words the list is scanned for."""
    state = pricing.billing_state(tenant, today)
    if state in (pricing.CLOSED, pricing.SUSPENDED):
        return tenant.get_status_display()
    if tenant.paid_until is None:
        return 'Courtesy'
    days = (tenant.paid_until - today).days
    if days < 0:
        return f'Late by {-days} d'
    return f'{"Trial" if pricing.on_trial(tenant) else "Paid"}, {days} d left'


# The list's filter, as queries. They must agree with pricing.billing_state.
def standing_filters(today) -> dict:
    active = Q(status=Tenant.Status.ACTIVE)
    trial = Q(trial_until__isnull=False, paid_until=F('trial_until'))
    return {
        'late': active & Q(paid_until__lt=today),
        'due': active & Q(paid_until__range=(today, today + timedelta(days=pricing.NOTICE_DAYS))),
        'trial': active & trial & Q(paid_until__gte=today),
        'paying': active & Q(paid_until__gte=today) & ~trial,
        'courtesy': active & Q(paid_until=None),
    }
