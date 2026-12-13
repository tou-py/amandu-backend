from django.conf import settings
from django.db import models


class KyoPayment(models.Model):
    """
    Money a business sent Kyo. Not to be confused with accounting's CashEntry,
    which is money the business's own clients paid it.

    Append-only: a row says what arrived and what it did to `paid_until`, and
    only the refund fields are ever written afterwards. It outlives its tenant,
    because tax records do, so the name is a snapshot. No owner's name, email or
    phone is stored here.
    """

    class Refund(models.TextChoices):
        # They changed their mind within pricing.REFUND_DAYS: the period goes back.
        WITHDRAWAL = 'withdrawal', 'Withdrawal'
        # A duplicate, or more than was owed: the period stays.
        EXCESS = 'excess', 'Excess'

    tenant = models.ForeignKey(
        'tenancy.Tenant', on_delete=models.SET_NULL, null=True, related_name='kyo_payments',
    )
    tenant_name = models.CharField(max_length=120)
    # Guaraníes, what actually arrived, which is not always what was owed.
    amount = models.PositiveIntegerField()
    # 0 is money that bought nothing: a second transfer for the same month.
    months = models.PositiveSmallIntegerField()
    # pricing.monthly_lines at that moment: one month, whatever `months` says.
    lines = models.JSONField()
    # The transfer's own date. The refund window counts from it.
    paid_on = models.DateField()
    reference = models.CharField(max_length=80, blank=True)
    paid_until_before = models.DateField(null=True, blank=True)
    paid_until_after = models.DateField(null=True, blank=True)
    recorded_by = models.ForeignKey(
        settings.AUTH_USER_MODEL, on_delete=models.SET_NULL, null=True, related_name='+',
    )
    recorded_at = models.DateTimeField(auto_now_add=True)

    # ponytail: on the row, because one refund per payment covers both cases in
    # the policy. A table of its own the day a payment needs two.
    refund_kind = models.CharField(max_length=20, choices=Refund.choices, blank=True)
    refund_amount = models.PositiveIntegerField(null=True, blank=True)
    refund_requested_on = models.DateField(null=True, blank=True)
    refunded_on = models.DateField(null=True, blank=True)
    refund_reference = models.CharField(max_length=80, blank=True)
    refunded_by = models.ForeignKey(
        settings.AUTH_USER_MODEL, on_delete=models.SET_NULL, null=True, blank=True, related_name='+',
    )

    class Meta:
        db_table = 'tb_kyo_payment'
        ordering = ('-paid_on', '-pk')
        constraints = [
            models.CheckConstraint(
                condition=models.Q(refund_amount=None) | models.Q(refund_amount__lte=models.F('amount')),
                name='kyo_payment_refund_within_amount',
            ),
        ]

    def __str__(self):
        return f'{self.tenant_name}, {self.paid_on}'
