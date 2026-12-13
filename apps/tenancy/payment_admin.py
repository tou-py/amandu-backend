"""The admin's money pages: what a business paid Kyo, and giving it back."""
import logging
from datetime import timedelta
from smtplib import SMTPException

from django import forms
from django.contrib import messages
from django.core.exceptions import PermissionDenied
from django.db import transaction
from django.http import Http404
from django.shortcuts import redirect
from django.template.response import TemplateResponse
from django.urls import reverse
from django.utils import timezone

from apps.accounts.emails import send_refund_email
from apps.accounts.models import Membership
from apps.commons.form_fields import GuaraniesField, PastDateField, guaranies
from apps.tenancy import payments, pricing
from apps.tenancy.models import KyoPayment, Tenant

logger = logging.getLogger(__name__)

# What the register page offers. 0 is a transfer that bought nothing.
MONTHS = (1, 3, 6, 0)


class RegisterPaymentForm(forms.Form):
    amount = GuaraniesField(min_value=1, max_value=2_000_000_000, label='Amount received (Gs.)')
    paid_on = PastDateField(label='Date of the transfer')
    reference = forms.CharField(max_length=80, required=False, help_text="The bank's reference, if there is one.")
    # What the account looked like when the page opened: see _account_mark.
    seen = forms.CharField(widget=forms.HiddenInput)


def _account_mark(tenant) -> str:
    """Changes with every payment and every edit of the date, so a double click or
    a page left open cannot register the same transfer twice."""
    last = tenant.kyo_payments.order_by('-pk').values_list('pk', flat=True).first()
    return f'{tenant.paid_until}/{last}'


def register_payment_page(model_admin, request, tenant_id):
    """One business at a time: each transfer has its own amount and date."""
    if not model_admin.has_change_permission(request):
        raise PermissionDenied
    tenant = Tenant.objects.filter(pk=tenant_id).first()
    months = {str(n): n for n in MONTHS}.get(request.GET.get('months', '1'))
    if tenant is None or months is None:
        raise Http404
    lines = pricing.monthly_lines(tenant, Membership.professionals_for(tenant).count())
    month_total = sum(line['amount'] for line in lines)

    form = RegisterPaymentForm(request.POST or None, initial={
        'amount': month_total * months or None,
        'paid_on': timezone.localdate(),
        'seen': _account_mark(tenant),
    })
    if request.method == 'POST' and form.is_valid():
        data = form.cleaned_data
        with transaction.atomic():
            locked = Tenant.objects.select_for_update().get(pk=tenant.pk)
            fresh = _account_mark(locked) == data['seen']
            if fresh:
                payment = payments.register_payment(
                    locked, months=months, amount=data['amount'], paid_on=data['paid_on'],
                    reference=data['reference'], recorded_by=request.user,
                )
        if fresh:
            done = f'paid until {payment.paid_until_after:%d/%m/%Y}' if months else 'the account did not move'
            messages.success(request, f'{guaranies(payment.amount)} from {tenant.name} registered: {done}.')
            return redirect('admin:tenancy_tenant_change', tenant.pk)
        form.add_error(None, 'This account changed since the page was opened. Check that the '
                             'payment is not registered already, then open the page again.')

    return TemplateResponse(request, 'admin/kyo/payment_form.html', {
        **model_admin.admin_site.each_context(request),
        'title': f'Register a payment: {tenant.name}',
        'form': form,
        'choices': [
            (f'{n} month{"s" * (n > 1)}' if n else 'Buys no months (sent twice, or by mistake)', n, n == months)
            for n in MONTHS
        ],
        'facts': [
            ('Paid until', f'{tenant.paid_until:%d/%m/%Y}' if tenant.paid_until else 'No date: a courtesy account. '
             'Registering months starts its clock.'),
            ('Status', tenant.get_status_display()),
            ('One month', f'{guaranies(month_total)} ({", ".join(line["concept"] for line in lines)})'),
        ],
        'submit': 'Register payment',
        'back': reverse('admin:tenancy_tenant_change', args=[tenant.pk]),
        'opts': Tenant._meta,
    })


class RefundForm(forms.Form):
    kind = forms.ChoiceField(widget=forms.RadioSelect, choices=[
        (KyoPayment.Refund.WITHDRAWAL, 'They changed their mind: all of it, and the account goes back'),
        (KyoPayment.Refund.EXCESS, 'Paid twice or too much: the account does not move'),
    ])
    amount = GuaraniesField(label='Amount to give back (Gs.)')
    requested_on = PastDateField(label='They asked on', help_text='This date decides whether they were in time.')
    refunded_on = PastDateField(label='Transferred back on')
    reference = forms.CharField(max_length=80, required=False, help_text="The bank's reference, sent to the owner.")


def _told_the_owner(payment) -> bool:
    """The refund is already saved: a mail server that fails must not hide it."""
    try:
        return bool(send_refund_email(payment))
    except (SMTPException, OSError):
        logger.exception('Refund email failed for payment %s', payment.pk)
        return False


def refund_page(model_admin, request, payment_id):
    if not request.user.has_perm('tenancy.change_kyopayment'):
        raise PermissionDenied
    payment = KyoPayment.objects.select_related('tenant').filter(pk=payment_id).first()
    if payment is None:
        raise Http404
    today = timezone.localdate()

    form = RefundForm(request.POST or None, initial={
        'kind': KyoPayment.Refund.WITHDRAWAL if payment.months else KyoPayment.Refund.EXCESS,
        'amount': payment.amount, 'requested_on': today, 'refunded_on': today,
    })
    if request.method == 'POST' and form.is_valid():
        try:
            payment = payments.refund_payment(payment, refunded_by=request.user, **form.cleaned_data)
        except payments.RefundRefused as refusal:
            form.add_error(None, str(refusal))
        else:
            messages.success(request, f'{guaranies(payment.refund_amount)} back to {payment.tenant_name}, recorded.')
            if not _told_the_owner(payment):
                messages.warning(request, 'No email went out. Tell the owner yourself.')
            return redirect('admin:tenancy_kyopayment_change', payment.pk)

    before = f'{payment.paid_until_before:%d/%m/%Y}' if payment.paid_until_before else 'no date: it would never expire'
    return TemplateResponse(request, 'admin/kyo/payment_form.html', {
        **model_admin.admin_site.each_context(request),
        'title': f'Refund: {payment.tenant_name}',
        'form': form,
        'facts': [
            ('Paid', f'{guaranies(payment.amount)} on {payment.paid_on:%d/%m/%Y}, for {payment.months} month(s)'),
            ('Last day to ask', f'{payment.paid_on + timedelta(days=pricing.REFUND_DAYS):%d/%m/%Y}'),
            ('Account goes back to', before if payment.months else 'This payment did not move it'),
        ],
        'submit': 'Record the refund',
        'back': reverse('admin:tenancy_kyopayment_change', args=[payment.pk]),
        'opts': KyoPayment._meta,
    })
