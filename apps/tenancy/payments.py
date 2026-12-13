"""
What money reaching Kyo does to a business's account. The one place that moves
paid_until for a payment: the admin calls it today, a gateway would call the same.
"""
from datetime import timedelta

from django.db import transaction
from django.utils import timezone

from apps.accounts.models import Membership
from apps.commons.dates import add_months
from apps.tenancy import pricing
from apps.tenancy.models import KyoPayment, Tenant


class RefundRefused(Exception):
    """The policy or the account's dates do not allow it. The text says why."""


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


def refund_refusal(payment, *, kind, amount, requested_on) -> str:
    """Why this refund cannot be given, or '' when it can. Reads and decides only."""
    if payment.refunded_on:
        return 'This payment was already refunded.'
    if requested_on < payment.paid_on:
        return 'It was requested before the payment was made. Check the date.'
    if kind == KyoPayment.Refund.EXCESS:
        if not 0 < amount <= payment.amount:
            return 'The refund must be between Gs. 1 and what was paid.'
        if payment.months and amount == payment.amount:
            return 'This payment bought months: giving all of it back is a withdrawal.'
        return ''
    if not payment.months:
        return 'This payment bought no months: give it back as an excess.'
    if amount != payment.amount:
        return 'A withdrawal gives back the whole payment.'
    # From the day it was asked, so a slow answer never costs the business its refund.
    last_day = payment.paid_on + timedelta(days=pricing.REFUND_DAYS)
    if requested_on > last_day:
        return f'The {pricing.REFUND_DAYS} days to ask ended on {last_day:%d/%m/%Y}.'
    # Going back to a stored date is only right while nothing moved it since: a
    # newer payment, or an edit by hand. A deleted tenant has no date to move.
    if payment.tenant and payment.tenant.paid_until != payment.paid_until_after:
        return (
            'The account\'s "paid until" changed after this payment. Refund the later '
            'payment first, or put the date back by hand.'
        )
    return ''


@transaction.atomic
def refund_payment(payment, *, kind, amount, requested_on, refunded_on, reference='', refunded_by=None) -> KyoPayment:
    """
    Record money Kyo gave back. A withdrawal also returns the account to the
    date it had; from there the normal path applies (read-only, then suspended
    by the sweep). It never closes the account.
    """
    tenant = Tenant.objects.select_for_update().filter(pk=payment.tenant_id).first()
    payment = KyoPayment.objects.select_for_update().get(pk=payment.pk)
    payment.tenant = tenant
    if refusal := refund_refusal(payment, kind=kind, amount=amount, requested_on=requested_on):
        raise RefundRefused(refusal)

    if kind == KyoPayment.Refund.WITHDRAWAL and tenant:
        tenant.paid_until = payment.paid_until_before
        if pricing.on_trial(tenant):
            # The dates match again, and the app would call it a trial.
            tenant.trial_until = None
        tenant.save(update_fields=['paid_until', 'trial_until', 'updated_at'])

    payment.refund_kind = kind
    payment.refund_amount = amount
    payment.refund_requested_on = requested_on
    payment.refunded_on = refunded_on
    payment.refund_reference = reference
    payment.refunded_by = refunded_by
    payment.save(update_fields=[
        'refund_kind', 'refund_amount', 'refund_requested_on', 'refunded_on', 'refund_reference', 'refunded_by',
    ])
    return payment
