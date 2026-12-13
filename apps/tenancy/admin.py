from functools import partial

from django import forms
from django.contrib import admin
from django.db.models import Count
from django.urls import path, reverse
from django.utils import timezone
from django.utils.html import format_html

# accounts depends on tenancy, not the other way round. The import below is the
# one exception and it is deliberate: the admin is a single cross-cutting surface
# by nature -- "who works here" is the first question anyone opens a tenant to
# answer, and it cannot be answered without the join row. Models only; importing
# apps.accounts.admin from here would be a real cycle.
from apps.accounts.models import Invitation, Membership
from apps.commons.form_fields import guaranies
from apps.tenancy import overview, pricing
from apps.tenancy.models import KyoPayment, Tenant
from apps.tenancy.payment_admin import refund_page, register_payment_page

admin.site.site_header = admin.site.site_title = 'Kyo'
admin.site.index_title = 'Home'
admin.site.index_template = 'admin/kyo/index.html'


class TenantOwnedAdminForm(forms.ModelForm):
    """
    TenantOwnedMixin marks `tenant` editable=False so that no serializer can ever
    be talked into writing another customer's tenant id. That guard also hides the
    field from every admin form, which would leave the platform owner unable to
    create a row for a tenant at all -- so it is re-added here, explicitly, in the
    one place where choosing the tenant IS the job.

    Frozen after creation on purpose. Moving an existing row to another tenant
    does not move what hangs off it: a client's appointments, a service's
    bookings, a category's services all stay behind, pointing across a tenant
    boundary that the rest of the system assumes cannot be crossed. That is a
    data migration, not a dropdown.
    """

    tenant = forms.ModelChoiceField(queryset=Tenant.objects.all())

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        if self.instance.pk:
            self.fields['tenant'].initial = self.instance.tenant_id
            # Disabled, not readonly: Django ignores the submitted value entirely
            # and falls back to `initial`, so a hand-crafted POST cannot move the
            # row either.
            self.fields['tenant'].disabled = True

    def save(self, commit=True):
        self.instance.tenant = self.cleaned_data['tenant']
        return super().save(commit)


class TenantOwnedAdmin(admin.ModelAdmin):
    """
    Base for everything that hangs off a tenant. Two things every one of them
    needs and none of them had: a settable tenant (above), and the tenant fetched
    in the same query as the list -- every list_display here shows it, which was
    one extra SELECT per row.
    """

    form = TenantOwnedAdminForm
    list_select_related = ('tenant',)

    def get_form(self, request, obj=None, change=False, **kwargs):
        """
        `tenant` is declared on the form above, not derived from the model, and
        the two paths meet badly here: the admin reads the field off base_fields
        to build its fieldsets, then hands that same list back as the model
        fields to build the form from -- where a non-editable name is a hard
        error. Dropping it from that second list is what lets a declared field
        stand in for a non-editable one. It survives in base_fields, so it still
        renders.

        System checks do not catch this; the page 500s on open. That is what
        apps/commons/test_admin_smoke.py is for.
        """
        fields = kwargs.get('fields')
        if fields:
            kwargs['fields'] = [name for name in fields if name != 'tenant']
        return super().get_form(request, obj, change=change, **kwargs)


class MembershipInline(admin.TabularInline):
    """
    Who works at this tenant, editable from the tenant page. The mirror image of
    the inline on the user page: the same rows, reached from whichever end the
    question started at.
    """

    model = Membership
    extra = 0
    autocomplete_fields = ('user',)
    fields = ('user', 'role', 'status', 'attends_appointments', 'joined_at')
    readonly_fields = ('joined_at',)


class InvitationInline(admin.TabularInline):
    """
    Invitations that have not been accepted yet. Read-only: an invitation is a
    token that was emailed to somebody, and editing the row here would not change
    the link already sitting in their inbox. It is here to answer "did it ever go
    out, and has it expired", which is the actual support question.
    """

    model = Invitation
    extra = 0
    can_delete = False
    fields = ('email', 'role', 'status', 'expires_at', 'created_at')
    readonly_fields = fields

    def get_queryset(self, request):
        return super().get_queryset(request).filter(status=Invitation.Status.PENDING)

    def has_add_permission(self, request, obj):
        return False


class KyoPaymentInline(admin.TabularInline):
    """What this business paid, newest first. Each row opens the payment, where
    the refund is."""

    model = KyoPayment
    extra = 0
    can_delete = False
    show_change_link = True
    verbose_name_plural = 'Payments to Kyo'
    fields = ('paid_on', 'amount', 'months', 'paid_until_after', 'reference', 'refund_amount', 'refunded_on')
    readonly_fields = fields

    def has_add_permission(self, request, obj):
        return False


class StandingFilter(admin.SimpleListFilter):
    title = 'account'
    parameter_name = 'account'

    def lookups(self, request, model_admin):
        return [
            ('late', 'Late'), ('due', f'Due in {pricing.NOTICE_DAYS} days'), ('trial', 'On trial'),
            ('paying', 'Paying'), ('courtesy', 'Courtesy'),
        ]

    def queryset(self, request, queryset):
        wanted = overview.standing_filters(timezone.localdate()).get(self.value())
        return queryset.filter(wanted) if wanted else queryset


@admin.register(Tenant)
class TenantAdmin(admin.ModelAdmin):
    list_display = (
        'name', 'account', 'paid_until', 'monthly_total', 'register_link',
        'member_count', 'client_count', 'phone', 'created_at',
    )
    list_filter = (StandingFilter, 'status', 'addon_cobros', 'addon_reservas', 'addon_facturacion')
    # The owner writes from their own address, so that finds the business too.
    search_fields = ('name', 'slug', 'phone', 'memberships__user__email')
    prepopulated_fields = {'slug': ('name',)}
    # Caja is turned on by counting the money in the app, never by a tick here.
    readonly_fields = ('addon_caja', 'created_at', 'updated_at')
    inlines = (KyoPaymentInline, MembershipInline, InvitationInline)
    actions = ('suspend', 'reactivate')
    fieldsets = (
        (None, {'fields': ('name', 'slug', 'status', 'phone')}),
        ('Billing', {
            'fields': ('paid_until', 'trial_until', 'addon_cobros', 'addon_caja', 'addon_reservas', 'addon_facturacion'),
            'description': (
                'Payment is a bank transfer confirmed by hand. Use the '
                '"Register payment" button rather than editing the date: it '
                'keeps the record and lifts a suspension. Leave "Paid until" empty for founders and '
                'courtesy accounts: they never expire, and their screens show the '
                'agreement instead of list prices. The plan is not set here: it is Solo '
                'with one member attending appointments and Equipo with more '
                '(see "Attends appointments" below).'
            ),
        }),
        ('Locale', {'fields': ('timezone', 'country')}),
        ('Timestamps', {'fields': ('created_at', 'updated_at')}),
    )

    def save_model(self, request, obj, form, change):
        # Caja needs Cobros (a CHECK): dropping one drops the other, as the API does.
        obj.addon_caja = obj.addon_caja and obj.addon_cobros
        super().save_model(request, obj, form, change)

    def get_queryset(self, request):
        # distinct=True on both, and it is not decoration: two joins in one query
        # multiply each other, so a tenant with 3 members and 40 clients would
        # otherwise report 120 of each.
        return super().get_queryset(request).annotate(
            _members=Count('memberships', distinct=True),
            _clients=Count('scheduling_client_set', distinct=True),
            _professionals=overview.PROFESSIONALS,
        )

    @admin.display(description='One month')
    def monthly_total(self, tenant):
        """What the next transfer should be, so confirming one is a comparison."""
        return guaranies(overview.month_total(tenant))

    @admin.display(description='Account', ordering='paid_until')
    def account(self, tenant):
        return overview.standing(tenant, timezone.localdate())

    @admin.display(description='Members', ordering='_members')
    def member_count(self, tenant):
        """Links through to the memberships filtered to this tenant, because the
        next thing anyone does after reading the number is go look at the list."""
        url = reverse('admin:accounts_membership_changelist')
        return format_html('<a href="{}?tenant__id__exact={}">{}</a>', url, tenant.pk, tenant._members)

    @admin.display(description='Clients', ordering='_clients')
    def client_count(self, tenant):
        return tenant._clients

    def get_urls(self):
        return [
            path(
                '<int:tenant_id>/register-payment/',
                self.admin_site.admin_view(partial(register_payment_page, self)),
                name='tenancy_tenant_register_payment',
            ),
            *super().get_urls(),
        ]

    @admin.display(description='')
    def register_link(self, tenant):
        url = reverse('admin:tenancy_tenant_register_payment', args=[tenant.pk])
        return format_html('<a href="{}">Register payment</a>', url)

    @admin.action(description='Suspend (cut off access, keep the data)')
    def suspend(self, request, queryset):
        """The manual counterpart of the billing sweep, for the reasons money is
        not: abuse, a dispute, a tenant asking to be paused."""
        count = queryset.exclude(status=Tenant.Status.CLOSED).update(
            status=Tenant.Status.SUSPENDED, updated_at=timezone.now()
        )
        self.message_user(request, f'{count} tenant(s) suspended.')

    @admin.action(description='Reactivate')
    def reactivate(self, request, queryset):
        today = timezone.localdate()
        # Read before the update, or the warning below can never fire.
        lapsed = [
            t.name
            for t in queryset.filter(status=Tenant.Status.SUSPENDED, paid_until__lt=today)
        ]

        count = queryset.filter(status=Tenant.Status.SUSPENDED).update(
            status=Tenant.Status.ACTIVE, updated_at=timezone.now()
        )
        self.message_user(request, f'{count} tenant(s) reactivated.')

        if lapsed:
            # Otherwise this looks like it silently failed: the sweep runs every
            # five minutes and will suspend them straight back for the reason
            # nobody changed.
            self.message_user(
                request,
                'Still unpaid, so the sweep will suspend again within minutes: '
                f'{", ".join(lapsed)}. Register the payment instead.',
                level='WARNING',
            )


@admin.register(KyoPayment)
class KyoPaymentAdmin(admin.ModelAdmin):
    """
    Read-only. These are the records tax and refunds rest on, so a wrong one is
    answered with another row or a refund, never edited or deleted.
    """

    list_display = ('paid_on', 'tenant_name', 'received', 'months', 'paid_until_after', 'reference', 'refund_kind')
    list_filter = ('refund_kind', 'months')
    search_fields = ('tenant_name', 'reference')
    date_hierarchy = 'paid_on'

    @admin.display(description='Amount', ordering='amount')
    def received(self, payment):
        return guaranies(payment.amount)

    def get_urls(self):
        return [
            path(
                '<int:payment_id>/refund/',
                self.admin_site.admin_view(partial(refund_page, self)),
                name='tenancy_kyopayment_refund',
            ),
            *super().get_urls(),
        ]

    def has_add_permission(self, request):
        return False

    def has_change_permission(self, request, obj=None):
        return False

    def has_delete_permission(self, request, obj=None):
        return False
