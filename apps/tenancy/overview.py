"""Where every business stands with Kyo, for the admin's list and its home page."""
from datetime import timedelta

from django.db.models import Count, F, Q, Sum
from django.urls import reverse

from apps.accounts.models import Membership
from apps.commons.form_fields import guaranies
from apps.tenancy import pricing
from apps.tenancy.models import KyoPayment, Tenant

# The same people Membership.professionals_for counts, for a whole list at once.
PROFESSIONALS = Count(
    'memberships',
    filter=Q(memberships__status=Membership.Status.ACTIVE, memberships__attends_appointments=True),
    distinct=True,
)

# How long a business suspended for not paying stays on the list to chase.
CHASE_DAYS = 60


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


def received_in_month(today) -> int:
    """What arrived this month minus what went back this month."""
    paid = KyoPayment.objects.filter(paid_on__year=today.year, paid_on__month=today.month)
    back = KyoPayment.objects.filter(refunded_on__year=today.year, refunded_on__month=today.month)
    return (paid.aggregate(n=Sum('amount'))['n'] or 0) - (back.aggregate(n=Sum('refund_amount'))['n'] or 0)


def home(today) -> dict:
    filters = standing_filters(today)
    tenants = Tenant.objects.annotate(_professionals=PROFESSIONALS)
    unpaid = Q(status=Tenant.Status.SUSPENDED, paid_until__range=(today - timedelta(days=CHASE_DAYS), today))
    paying = list(tenants.filter(filters['paying']))
    businesses = reverse('admin:tenancy_tenant_changelist')
    return {
        'figures': [
            ('Received this month', guaranies(received_in_month(today)), reverse('admin:tenancy_kyopayment_changelist')),
            ('Expected each month', guaranies(sum(map(month_total, paying))), ''),
            ('Paying', len(paying), f'{businesses}?account=paying'),
            ('On trial', tenants.filter(filters['trial']).count(), f'{businesses}?account=trial'),
        ],
        'collect': [
            {
                'tenant': tenant,
                'standing': standing(tenant, today),
                'month': guaranies(month_total(tenant)),
                'whatsapp': str(tenant.phone).lstrip('+') if tenant.phone else '',
            }
            for tenant in tenants.filter(filters['late'] | filters['due'] | unpaid).order_by('paid_until', 'name')
        ],
    }
