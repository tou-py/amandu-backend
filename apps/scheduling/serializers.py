from datetime import datetime, timedelta
from zoneinfo import ZoneInfo

import phonenumbers
from django.core.exceptions import ValidationError as DjangoValidationError
from django.db import IntegrityError, transaction
from django.db.models import prefetch_related_objects
from drf_spectacular.utils import extend_schema_field
from phonenumber_field.serializerfields import PhoneNumberField
from rest_framework import serializers

from apps.accounting.models import CashEntry
from apps.accounting.serializers import CashEntrySerializer
from apps.accounts.models import Membership
from apps.commons import images
from apps.scheduling import billing
from apps.scheduling.availability import REFUSALS, opening_check
from apps.scheduling.models import (
    MAX_OCCURRENCES,
    Appointment,
    AppointmentClient,
    AppointmentSeries,
    Category,
    Client,
    ClientField,
    Plan,
    Service,
    Subscription,
    TimeOff,
    WorkSchedule,
)


class ClientFieldSerializer(serializers.ModelSerializer):
    """
    The definition of one extra question, not an answer to it.

    `key` is create-only: it is what every stored answer is filed under, so
    changing it would orphan them all silently. Editing the wording is what
    `label` is for; actually renaming the key is a data migration.
    """

    # Declared rather than inferred from the model's JSONField, which has no shape
    # and therefore documents itself as "any JSON at all" -- a generated client
    # gets `unknown` and has to cast its way back to the list this always is.
    # It also does the list-of-strings checking that validate() would otherwise
    # repeat by hand.
    options = serializers.ListField(child=serializers.CharField(), required=False)

    class Meta:
        model = ClientField
        fields = (
            'id', 'key', 'label', 'kind', 'options', 'required', 'position',
            'created_at', 'updated_at',
        )
        read_only_fields = ('id', 'created_at', 'updated_at')

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        if self.instance is not None:
            self.fields['key'].read_only = True

    def validate_key(self, value):
        tenant = getattr(self.context.get('request'), 'tenant', None)
        if tenant is None:
            return value
        # Mirrors TenantUniqueNameMixin: the constraint guarantees it, this turns
        # the operator's duplicate into a 400 instead of a 500.
        if ClientField.objects.for_tenant(tenant).filter(key=value).exists():
            raise serializers.ValidationError('A field with this key already exists.')
        return value

    def validate(self, attrs):
        """
        A choice field with nothing to choose from is a broken form, and options
        on a text field is a promise nothing keeps. On a PATCH either half may be
        missing, so both fall back to the instance.
        """
        kind = attrs.get('kind') or getattr(self.instance, 'kind', ClientField.Kind.TEXT)
        options = attrs.get('options')
        if options is None:
            options = getattr(self.instance, 'options', [])

        if kind == ClientField.Kind.SELECT:
            if not options:
                raise serializers.ValidationError(
                    {'options': 'A choice field needs at least one option.'}
                )
            if len(set(options)) != len(options):
                raise serializers.ValidationError({'options': 'Options must be distinct.'})
        elif options:
            raise serializers.ValidationError(
                {'options': f'Only a choice field takes options, this one is {kind}.'}
            )

        self._check_answers_survive(kind, options)
        return attrs

    def _check_answers_survive(self, kind, options):
        """
        An edit may not invalidate answers already given.

        Two ways it can. Changing the kind leaves every stored value in the old
        shape -- text answers under a field now declared a number -- and removing
        an option leaves answers pointing at a choice that no longer exists.
        Either way ClientSerializer refuses those clients on their next save, so
        the file becomes uneditable over data nobody can see or fix from the form.
        Same failure the orphaned key would cause after a delete, arriving through
        a different door.

        Only blocked once somebody has actually answered: correcting a field
        minutes after creating it is exactly what an owner should be able to do.
        Widening a choice list is always fine -- it invalidates nothing.
        """
        if self.instance is None:
            return

        removed = set(self.instance.options or []) - set(options or [])
        if kind == self.instance.kind and not removed:
            return

        answered = Client.objects.for_tenant(self.instance.tenant).filter(
            custom_data__has_key=self.instance.key
        )
        if not answered.exists():
            return

        problem = (
            'type' if kind != self.instance.kind
            else f'options ({", ".join(sorted(removed))})'
        )
        raise serializers.ValidationError(
            f'Clients have already answered this field, so its {problem} cannot change. '
            'Create a new field instead.'
        )


class ClientSerializer(serializers.ModelSerializer):
    """
    `tenant` is absent on purpose. It is `editable=False` on TenantOwnedMixin, so
    ModelSerializer never builds a field for it, and no payload can reassign a client
    to another tenant. The view sets it from the authenticated request.
    """

    phone = PhoneNumberField(required=False, allow_blank=True)
    # Same reason as ClientField.options: the model's JSONField documents itself
    # as any JSON whatsoever, so a generated client sees `unknown` where this is
    # always an object keyed by field key. DictField also rejects a list or a
    # string before validate() ever runs.
    custom_data = serializers.DictField(required=False)
    # Annotated by ClientViewSet.get_queryset. A client just created was never
    # read through it and has had no visit either way, hence the null.
    last_visit = serializers.DateTimeField(read_only=True, allow_null=True)

    class Meta:
        model = Client
        fields = (
            'id', 'name', 'phone', 'email', 'birth_date', 'notes', 'custom_data', 'active',
            'last_visit', 'created_at', 'updated_at',
        )
        read_only_fields = ('id', 'created_at', 'updated_at')

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        # The package resolves the region from PHONENUMBER_DEFAULT_REGION, which is a
        # single global value -- but the right region is per tenant, and a model field
        # cannot know which row it is validating. So it is set here, per request.
        # Safe to mutate: DRF deep-copies field instances for every serializer
        # instance precisely so they can be modified individually.
        tenant = getattr(self.context.get('request'), 'tenant', None)
        if tenant is not None and tenant.country:
            self.fields['phone'].region = tenant.country

    def validate(self, attrs):
        self._check_phone(attrs)
        self._check_custom_data(attrs)
        return attrs

    def _check_phone(self, attrs):
        """
        The database constraint still guarantees exact uniqueness; this is the
        wider net in front of it, and it stays check-then-insert, so two
        concurrent creates can both pass here and the constraint decides.
        """
        phone = attrs.get('phone')
        if not phone:
            return

        others = Client.objects.for_tenant(self.context['request'].tenant)
        if self.instance is not None:
            others = others.exclude(pk=self.instance.pk)

        tail = str(phone.national_number)[-7:]

        for other in others.filter(phone__endswith=tail).iterator():
            match = phonenumbers.is_number_match(str(phone), str(other.phone))
            if match != phonenumbers.MatchType.NO_MATCH:
                raise serializers.ValidationError(
                    {'phone': 'A client with this phone already exists.'}
                )

    def _check_custom_data(self, attrs):
        """
        Every answer must match a question this tenant actually asks, and answer
        it in the right shape. The column is schemaless jsonb, so this is the only
        thing standing between a form and a file full of garbage.

        `custom_data` is replaced whole, never merged: a form submits the answers
        it has, and merging would make clearing an answer impossible -- the key
        would simply be missing, which is indistinguishable from "not touched".
        So the required check runs on a create and on any write that sends the
        field, and a PATCH that omits it leaves the answers exactly as they were.
        That is also what keeps adding a required field later from freezing every
        client edited for another reason.

        Unknown keys are rejected rather than dropped: silently discarding text
        somebody typed is the one outcome nobody can debug. Orphans left behind
        by a deleted definition cannot reach here -- ClientFieldViewSet strips
        them from the stored data at delete time.
        """
        if 'custom_data' not in attrs and self.instance is not None:
            return

        # Already known to be a dict if present: the DictField above rejects
        # anything else before this runs.
        data = attrs.get('custom_data') or {}
        tenant = self.context['request'].tenant
        definitions = {f.key: f for f in ClientField.objects.for_tenant(tenant)}

        unknown = sorted(set(data) - set(definitions))
        if unknown:
            raise serializers.ValidationError(
                {'custom_data': f'No such field for this tenant: {", ".join(unknown)}.'}
            )

        cleaned = {}
        errors = {}
        for key, definition in definitions.items():
            value = data.get(key)
            # None and '' both mean unanswered. Storing either would be a key
            # that reads as an answer and is not one, so the pair is dropped.
            if value is None or value == '':
                if definition.required:
                    errors[key] = 'This field is required.'
                continue
            try:
                cleaned[key] = definition.clean_value(value)
            except DjangoValidationError as exc:
                errors[key] = exc.messages

        if errors:
            raise serializers.ValidationError({'custom_data': errors})

        attrs['custom_data'] = cleaned


class TenantUniqueNameMixin:
    """
    Turns `UniqueConstraint(fields=['tenant', 'name'])` into a 400 instead of a 500.

    DRF would normally build a UniqueTogetherValidator from that constraint, but
    it skips any constraint whose sources the serializer does not all map
    (rest_framework/serializers.py, `get_unique_together_validators`) -- and
    `tenant` is never one, because TenantOwnedMixin marks it `editable=False` so
    no payload can reassign a row to another tenant. So the duplicate used to
    reach the database as an unhandled IntegrityError: a 500 reporting an
    operator's ordinary typo as a server fault.

    Deliberately stricter than the constraint, which is case-sensitive: two
    categories called "Hair" and "hair" would be two rows the database accepts
    and no human can tell apart in a select.

    Like ClientSerializer.validate, this stays check-then-insert -- two
    concurrent creates can both pass here and the constraint decides. It is the
    wider, kinder net in front of the guarantee, not the guarantee itself.
    """

    def validate_name(self, value):
        request = self.context.get('request')
        tenant = getattr(request, 'tenant', None)
        if tenant is None:
            return value

        others = self.Meta.model.objects.for_tenant(tenant).filter(name__iexact=value)
        if self.instance is not None:
            others = others.exclude(pk=self.instance.pk)

        if others.exists():
            label = self.Meta.model._meta.verbose_name
            raise serializers.ValidationError(f'A {label} with this name already exists.', code='name_taken')
        return value


class CategorySerializer(TenantUniqueNameMixin, serializers.ModelSerializer):
    class Meta:
        model = Category
        fields = ('id', 'name', 'created_at', 'updated_at')
        read_only_fields = ('id', 'created_at', 'updated_at')


class ServiceSerializer(images.ImageKeysMixin, TenantUniqueNameMixin, serializers.ModelSerializer):
    # Attached after the service exists: the upload is signed for its id.
    image_key = images.KeyField('service')
    image_url = images.UrlField(source='image_key')
    # The small version, for a list; it has no column (images.thumb_key).
    image_thumb_url = images.ThumbUrlField(source='image_key')
    # The carousel's second and third pictures, cropped to the same ratio.
    image_2_key = images.KeyField('gallery')
    image_2_url = images.UrlField(source='image_2_key')
    image_3_key = images.KeyField('gallery')
    image_3_url = images.UrlField(source='image_3_key')

    class Meta:
        model = Service
        # `created_by` is the membership id, so the UI can tell a staff member
        # which services are theirs to edit (ManagesService).
        fields = (
            'id', 'name', 'description', 'price', 'duration', 'category',
            'image_key', 'image_ratio', 'image_url', 'image_thumb_url',
            'image_2_key', 'image_2_url', 'image_3_key', 'image_3_url',
            'created_by', 'created_at', 'updated_at',
        )
        read_only_fields = ('id', 'created_by', 'created_at', 'updated_at')

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        tenant = getattr(self.context.get('request'), 'tenant', None)
        if tenant is not None:
            self.fields['category'].queryset = Category.objects.for_tenant(tenant)

    def validate(self, attrs):
        attrs = super().validate(attrs)
        # KeyField sees one slot at a time; both slots in one request is here.
        if attrs.get('image_2_key') and attrs.get('image_2_key') == attrs.get('image_3_key'):
            raise serializers.ValidationError(
                {'image_3_key': 'This image is already attached elsewhere.'}, code='image_taken',
            )
        current = self.instance.image_key if self.instance else None
        new_image = attrs.get('image_key') not in (None, current)
        # The ratio is how the uploaded picture was cropped: relabelling the
        # same picture would stretch or crop it on the public page.
        ratio = attrs.get('image_ratio')
        if ratio is not None and not new_image and ratio != getattr(self.instance, 'image_ratio', None):
            raise serializers.ValidationError(
                {'image_ratio': 'The ratio changes only with a new image.'}, code='image_ratio_alone',
            )
        # A panel on the old bundle attaches without a ratio, and crops to 4:3.
        if new_image and ratio is None:
            attrs['image_ratio'] = Service.ImageRatio.LANDSCAPE
        return attrs


class ProfessionalScopedMixin:
    """
    Scopes the `professional` field to this tenant's bookable staff.

    Without it the field accepts any membership id in the database, which is how
    one tenant writes a working week into another's diary. The queryset is the
    same `professionals_for` the agenda validates against, so "who can be given
    hours" and "who can be booked" cannot drift apart.
    """

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        tenant = getattr(self.context.get('request'), 'tenant', None)
        if tenant is not None:
            self.fields['professional'].queryset = Membership.professionals_for(tenant)


class WorkScheduleSerializer(ProfessionalScopedMixin, serializers.ModelSerializer):
    class Meta:
        model = WorkSchedule
        fields = (
            'id', 'professional', 'weekday', 'start_time', 'end_time',
            'created_at', 'updated_at',
        )
        read_only_fields = ('id', 'created_at', 'updated_at')

    def validate(self, attrs):
        """
        Checked here as well as by the database constraint, because a 400 naming
        the field is a usable answer and a 500 from an IntegrityError is not.
        """
        start = attrs.get('start_time', getattr(self.instance, 'start_time', None))
        end = attrs.get('end_time', getattr(self.instance, 'end_time', None))
        if start is not None and end is not None and end <= start:
            raise serializers.ValidationError(
                {'end_time': 'The end of a shift must come after its start.'}
            )
        return attrs


class ShiftSerializer(serializers.Serializer):
    """One stretch of a week sent whole (WeekSerializer)."""

    # The model's own choices, so the schema names one weekday enum, not two.
    weekday = serializers.ChoiceField(choices=WorkSchedule._meta.get_field('weekday').choices)
    start_time = serializers.TimeField()
    end_time = serializers.TimeField()

    def validate(self, attrs):
        if attrs['end_time'] <= attrs['start_time']:
            raise serializers.ValidationError(
                {'end_time': 'The end of a shift must come after its start.'}
            )
        return attrs


class WeekSerializer(ProfessionalScopedMixin, serializers.Serializer):
    """
    A professional's whole week, replacing what they had. The shape the
    schedule screen thinks in -- "Monday to Friday, 9 to 6", "the same as Ana"
    -- sent as one request, so a copy or a five-day change lands entirely or
    not at all instead of leaving a half-written week behind a failed request.
    """

    professional = serializers.PrimaryKeyRelatedField(queryset=Membership.objects.none())
    shifts = ShiftSerializer(many=True)

    def validate_shifts(self, shifts):
        # The same start twice on one day is the unique constraint's refusal;
        # said here as a 400 rather than a 500 from the IntegrityError.
        starts = [(shift['weekday'], shift['start_time']) for shift in shifts]
        if len(starts) != len(set(starts)):
            raise serializers.ValidationError('Two stretches start at the same time on one day.')
        return shifts


class TimeOffSerializer(ProfessionalScopedMixin, serializers.ModelSerializer):
    """
    A stretch taken out of the working week. `professional` null on purpose
    means the whole tenant is shut, so it stays writable rather than being
    filled in from the request.
    """

    class Meta:
        model = TimeOff
        fields = ('id', 'professional', 'start', 'end', 'reason',
                  'created_at', 'updated_at')
        read_only_fields = ('id', 'created_at', 'updated_at')

    def validate(self, attrs):
        start = attrs.get('start', getattr(self.instance, 'start', None))
        end = attrs.get('end', getattr(self.instance, 'end', None))
        if start is not None and end is not None and end <= start:
            raise serializers.ValidationError(
                {'end': 'Time off must end after it starts.'}
            )
        return attrs


class ProfessionalSerializer(serializers.ModelSerializer):
    """
    Read model of a membership as the agenda needs it: who can be booked and how
    to label them. Deliberately not the membership itself -- role and status are
    access facts, and the agenda only needs an id and a name.
    """

    name = serializers.CharField(source='display_name', read_only=True)
    # The face next to the name; null means the initials disc.
    photo_url = images.UrlField(source='photo_key')

    class Meta:
        model = Membership
        fields = ('id', 'name', 'photo_url')


class PeriodSerializer(serializers.Serializer):
    """
    One plan period: its range, the month that names it ("octubre"), what it
    costs and when it falls due. Read-only and described by hand, like
    ActiveMembershipSerializer: billing.Period builds it, this documents it.
    """

    subscription = serializers.IntegerField(source='subscription.id')
    start = serializers.DateField()
    # The last day of the period, inclusive.
    end = serializers.DateField()
    name = serializers.CharField()
    amount = serializers.IntegerField()
    # The start plus the business's grace days. Overdue from the day AFTER.
    due_date = serializers.DateField()
    overdue = serializers.BooleanField()


class PeriodRangeSerializer(serializers.Serializer):
    start = serializers.DateField()
    end = serializers.DateField()
    name = serializers.CharField()


class UnpaidTurnSerializer(serializers.Serializer):
    """A past turn nobody paid for, with what its billing state charges."""

    appointment = serializers.UUIDField()
    # Whose turn it is: staff charge only their own, so a screen knows what to offer.
    professional = serializers.IntegerField()
    start = serializers.DateTimeField()
    service_name = serializers.CharField()
    amount = serializers.IntegerField()


class BillingSerializer(serializers.Serializer):
    """
    What ONE attendee of ONE turn owes, decided by the API (billing.py) so the
    front end only renders it. Exactly one state, evaluated in this order, the
    first that applies winning:

      paid       a live payment is linked to this turn and client
      plan_owed  the client has a subscription with an overdue period, today
      covered    a subscription covers the turn's period and category, quota left
      extra      a subscription is active but the quota is used up or the
                 category is not included, and the service has a price
      charge     nothing covers it and the service has a price
      no_price   nothing covers it and the service has no price
      no_show    the attendee did not come and would otherwise be extra,
                 charge or no_price: owes nothing, but the turn can still be
                 charged on purpose (the shop bills absences)

    `amount` is what the action charges: the payment for `paid`, the owed
    periods' total for `plan_owed`, the service price for `extra`/`charge`,
    null for `covered`/`no_price`; for `no_show`, the price charging the
    absence would take (null if the service has none). The other fields are label data and are only
    filled for the state that uses them.
    """

    state = serializers.ChoiceField(choices=billing.State.ALL)
    amount = serializers.IntegerField(allow_null=True)
    # plan_owed: the periods owed, oldest first ("Debe septiembre y octubre").
    owed_periods = PeriodSerializer(many=True)
    # covered/extra: this turn's place in its period's quota ("Plan · 5 de 8"),
    # and the quota itself -- a null total is an unlimited plan.
    quota_used = serializers.IntegerField(allow_null=True)
    quota_total = serializers.IntegerField(allow_null=True)
    # paid: how the money arrived, and the entry to void it through.
    payment_method = serializers.ChoiceField(
        choices=CashEntry.PaymentMethod.choices, allow_null=True
    )
    cash_entry = serializers.IntegerField(allow_null=True)


class CurrentSubscriptionSerializer(serializers.Serializer):
    id = serializers.IntegerField()
    plan = serializers.IntegerField()
    plan_name = serializers.CharField()
    # The effective price: the override if set, else the plan's current price.
    price = serializers.IntegerField()
    price_override = serializers.IntegerField(allow_null=True)
    start_date = serializers.DateField()
    end_date = serializers.DateField(allow_null=True)
    # The period running today, or the first one if the plan has not started.
    current_period = PeriodRangeSerializer()
    # Turns in the period, had AND booked ahead (no-shows in, cancelled out).
    sessions_used = serializers.IntegerField()
    # How many of `sessions_used` are still to come.
    booked_ahead = serializers.IntegerField()
    # Both null on an unlimited plan. sessions_left = total - sessions_used:
    # what can still be booked.
    sessions_total = serializers.IntegerField(allow_null=True)
    sessions_left = serializers.IntegerField(allow_null=True)


class BillingSummarySerializer(serializers.Serializer):
    """The money header of a client file: the plan, what is owed, the total."""

    subscription = CurrentSubscriptionSerializer(allow_null=True)
    # Every started, unpaid period, oldest first; `overdue` tells the late ones
    # from the ones still inside their grace days.
    owed_periods = PeriodSerializer(many=True)
    unpaid_turns = UnpaidTurnSerializer(many=True)
    total = serializers.IntegerField()


class ReceivableRowSerializer(serializers.Serializer):
    """One client on a plan or owing something, and where they stand (billing.receivables)."""

    client = serializers.UUIDField()
    client_name = serializers.CharField()
    # E.164 or '': what "Recordar por WhatsApp" builds its wa.me link from.
    client_phone = serializers.CharField()
    state = serializers.ChoiceField(choices=('overdue', 'due_soon', 'up_to_date'))
    # The plan producing the debt or the next period. Null when only turns are owed.
    subscription = serializers.IntegerField(allow_null=True)
    overdue_periods = PeriodSerializer(many=True)
    unpaid_turns = UnpaidTurnSerializer(many=True)
    # What is owed now; 0 unless overdue.
    amount = serializers.IntegerField()
    oldest_debt = serializers.DateField(allow_null=True)
    # When not overdue: the next period to collect and the days until it falls
    # due (0 is today). Null when the plan has ended and is paid.
    next_period = PeriodSerializer(allow_null=True)
    days_left = serializers.IntegerField(allow_null=True)


class StandingSerializer(serializers.Serializer):
    """How many clients are in each state."""

    up_to_date = serializers.IntegerField()
    due_soon = serializers.IntegerField()
    overdue = serializers.IntegerField()


class ReceivablesSerializer(serializers.Serializer):
    # Everything owed now, across the overdue rows.
    total = serializers.IntegerField()
    standing = StandingSerializer()
    clients = ReceivableRowSerializer(many=True)


class AttendeeSerializer(serializers.ModelSerializer):
    """
    One person in the slot, with whether they turned up and what they owe for
    it. Flattens the through row so a client reads
    `{id, name, attendance, billing}` and never has to know a join table sits
    underneath.
    """

    id = serializers.UUIDField(source='client_id', read_only=True)
    name = serializers.CharField(source='client.name', read_only=True)
    # E.164 or '' -- what the appointment sheet builds a wa.me link from, so
    # writing to the person about this slot is one tap from the slot. Free of
    # queries because AppointmentViewSet prefetches `client_links__client`.
    phone = serializers.CharField(source='client.phone', read_only=True)
    # The client file's own notes ("knee injury", "prefers the left bed"),
    # read in the sheet with the client in the chair. Same prefetch, no query.
    notes = serializers.CharField(source='client.notes', read_only=True)
    # Who put them on this turn ("agregado por Carmen"); null for the public
    # page and for rows from before it was recorded.
    added_by = serializers.IntegerField(source='added_by_id', read_only=True, allow_null=True)
    added_by_name = serializers.SerializerMethodField()
    # Per attendee and not per appointment: a group class holds four people and
    # each one owes, or is covered, on their own. Rides on the roster the agenda
    # already has, because fetching a client file per name would be a round
    # trip per person, per slot, per day on screen.
    billing = serializers.SerializerMethodField()

    class Meta:
        model = AppointmentClient
        # Read-only here: attendance is recorded through its own action, so it
        # cannot ride along on an edit that was only meant to move the time.
        fields = ('id', 'name', 'phone', 'notes', 'added_by', 'added_by_name', 'attendance', 'billing')
        read_only_fields = fields

    def get_added_by_name(self, link) -> str | None:
        return link.added_by and link.added_by.display_name()

    @extend_schema_field(BillingSerializer)
    def get_billing(self, link):
        return BillingSerializer(billing.attendee_billing(link)).data


class VisitSerializer(serializers.ModelSerializer):
    """
    One appointment as it appears on a client's file: when, for what, with whom,
    whether they turned up and what was written down afterwards.

    Built on the through row and not on Appointment because the file is one
    person's history -- `attendance` is the answer for THIS client, and a slot
    holding four people has four different ones. Reading it from here also means
    the whole timeline is a single query with no per-visit lookup for the roster.
    """

    id = serializers.UUIDField(source='appointment_id', read_only=True)
    start = serializers.DateTimeField(source='appointment.start', read_only=True)
    end = serializers.DateTimeField(source='appointment.end', read_only=True)
    status = serializers.CharField(source='appointment.status', read_only=True)
    service_name = serializers.CharField(source='appointment.service.name', read_only=True)
    professional_name = serializers.CharField(
        source='appointment.professional.display_name', read_only=True
    )
    notes = serializers.CharField(source='appointment.notes', read_only=True)

    class Meta:
        model = AppointmentClient
        fields = (
            'id', 'start', 'end', 'status', 'service_name', 'professional_name',
            'attendance', 'notes',
        )
        read_only_fields = fields


class AttendanceSerializer(serializers.Serializer):
    """
    Body of the attendance action: one person, one verdict. Not a list -- the
    receptionist marks people as they walk in, and a whole-roster payload would
    make every partial update overwrite the ones already recorded.
    """

    client = serializers.UUIDField()
    attendance = serializers.ChoiceField(choices=AppointmentClient.Attendance.choices)


# How far a change on a turn of a series reaches: this turn, this turn and the
# later ones on its weekday ("todos los miércoles"), or every later one.
SCOPES = ('this', 'weekday', 'following')


class AppointmentCancelSerializer(serializers.Serializer):
    """
    Body of the cancel action. Not a ModelSerializer on purpose: cancelling takes
    a reason, not an appointment. Declaring it also stops the schema from
    advertising a whole Appointment as the payload, which is what drf-spectacular
    infers for a custom action from the viewset's serializer_class.
    """

    reason = serializers.CharField(required=False, allow_blank=True, trim_whitespace=True)
    # Who is not coming; nobody named is everybody. The others keep the turn.
    clients = serializers.PrimaryKeyRelatedField(queryset=Client.objects.none(), many=True, required=False)
    scope = serializers.ChoiceField(choices=SCOPES, required=False)

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        tenant = getattr(self.context.get('request'), 'tenant', None)
        if tenant is not None:
            self.fields['clients'].child_relation.queryset = Client.objects.for_tenant(tenant)


class JoinSerializer(serializers.Serializer):
    """
    Body of the join action: which of this turn's clients go to `into`, a turn
    of the same professional, and the reason the emptied turn is cancelled
    with (unused when somebody stays). The view checks the two turns against
    each other; this only scopes the ids to the request's tenant.
    """

    into = serializers.PrimaryKeyRelatedField(queryset=Appointment.objects.none())
    clients = serializers.PrimaryKeyRelatedField(queryset=Client.objects.none(), many=True, allow_empty=False)
    reason = serializers.CharField(required=False, allow_blank=True, trim_whitespace=True)

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        # No request while the schema is generated; the querysets stay empty then.
        tenant = getattr(self.context.get('request'), 'tenant', None)
        if tenant is not None:
            self.fields['into'].queryset = Appointment.objects.for_tenant(tenant)
            self.fields['clients'].child_relation.queryset = Client.objects.for_tenant(tenant)


def refuse_if_closed(tenant, professional, start, end, field='start'):
    """
    The clock's rule for a hand-made booking: inside the professional's working
    week and clear of time off (availability.opening_check), or a 400 whose
    `code` is `outside_working_hours` or `time_off`.
    """
    code = opening_check(tenant, professional, start, end)(start, end)
    if code:
        raise serializers.ValidationError({field: REFUSALS[code]}, code=code)


class AppointmentTemplateMixin:
    """
    The rules that describe a booking, wherever it comes from: one made by hand
    and one generated fifty at a time by a series answer to the same three
    questions -- may this tenant use these ids, may this caller book that
    professional, and does the roster fit.

    Shared rather than repeated because a rule written twice is a rule that
    disagrees with itself eventually. Declared fields stay on each serializer:
    DRF collects those from the class and from serializer bases, not from a
    plain mixin, so putting them here would silently drop them.
    """

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        tenant = getattr(self.context.get('request'), 'tenant', None)
        if tenant is not None:
            # Only active, bookable memberships of this tenant may be the professional.
            self.fields['professional'].queryset = Membership.professionals_for(tenant)
            self.fields['clients'].child_relation.queryset = Client.objects.for_tenant(tenant)
            self.fields['service'].queryset = Service.objects.for_tenant(tenant)

    def validate_professional(self, professional):
        """
        Whose day this appointment lands in.

        Staff book for themselves; owner, admin and coordinator book for the
        whole team. Enforced here rather than in the view because it is a fact
        about the payload, so it holds for a create, for a PATCH that reassigns
        an existing slot, and for a whole series alike.
        """
        membership = self.context['request'].membership
        if professional != membership and not membership.can_schedule_for_others():
            raise serializers.ValidationError(
                'Your role only allows booking appointments for yourself.'
            )
        return professional

    def _check_capacity(self, attrs):
        """
        The roster may not exceed the slot's ceiling.

        Here and not in a CheckConstraint because the roster lives in
        AppointmentClient: no constraint can count rows in a second table. So
        this is the only enforcement, which is why it has to cover BOTH ways the
        two can cross -- adding people, and lowering the ceiling under the people
        already booked. A PATCH that sends only `capacity` never touches
        `clients`, and one that sends only `clients` never touches `capacity`;
        each side falls back to the instance for the half it did not send.

        ponytail: two writes at once can still cross it -- one lowering capacity
        while the other fills the roster, each reading a value the other is about
        to change. Both are validated in isolation, so the result is an
        over-full slot that refuses the next edit until somebody widens it.
        A select_for_update on the appointment in the update path closes it, the
        day that stops being a curiosity.
        """
        if 'clients' in attrs:
            booked = len(attrs['clients'])
        elif self.instance is not None:
            booked = self.instance.client_links.count()
        else:
            booked = 0

        capacity = attrs.get('capacity')
        if capacity is None:
            # A create that omits the field is not unlimited -- it takes the
            # model default, so the check has to read it from the same place the
            # row is about to. getattr on a None instance would silently skip.
            capacity = getattr(
                self.instance, 'capacity', Appointment._meta.get_field('capacity').default,
            )

        if booked > capacity:
            raise serializers.ValidationError(
                f'This appointment holds {capacity} people and {booked} were booked.'
            )


class AppointmentSerializer(AppointmentTemplateMixin, serializers.ModelSerializer):
    """
    Every relation is scoped to the request tenant, so the four tenant paths
    (own, professional, clients, service) always agree -- the database does not
    check that `end` is derived from the service duration, never sent.

    The *_name fields exist so an agenda can render a slot without resolving
    three ids per appointment: a calendar showing a week is hundreds of rows, and
    the alternative is hundreds of round trips from a browser. They are read-only
    labels; the ids remain the writable contract.

    `clients` writes, `attendees` reads. The same people either way: one is the
    list of ids a booking is made from, the other is those people with their
    names and whether they turned up.
    """

    # Write-only: `attendees` already carries these people on the way out, with
    # their names and their attendance. Serialising the bare ids too would send
    # the same roster twice and cost a query per slot to do it.
    clients = serializers.PrimaryKeyRelatedField(
        many=True, allow_empty=False, queryset=Client.objects.none(), write_only=True
    )
    professional_name = serializers.CharField(source='professional.display_name', read_only=True)
    service_name = serializers.CharField(source='service.name', read_only=True)
    # Null when the service is not charged per session, which is the only signal
    # for that (Service.price). Carried on the slot because the charge step lives
    # on the appointment sheet and the agenda never fetches the service
    # catalogue: without it here the front end cannot tell a free class from an
    # unpriced one, and somebody ends up re-adding the business-type flag this
    # design exists to avoid. Free of queries -- `service` is already
    # select_related for `service_name`.
    service_price = serializers.IntegerField(source='service.price', read_only=True, allow_null=True)
    attendees = AttendeeSerializer(source='client_links', many=True, read_only=True)
    # Null when the booking came off the public page, where there is no member
    # of staff. `source` says which case it is outright, so a reader never has
    # to infer "a stranger asked for this" from a null or from the status --
    # which would stop being true the moment anything else creates a pending row.
    created_by_name = serializers.CharField(
        source='created_by.display_name', read_only=True, default=None,
    )

    class Meta:
        model = Appointment
        fields = (
            'id', 'professional', 'professional_name', 'clients', 'attendees',
            'service', 'service_name', 'service_price', 'start', 'end', 'status', 'capacity',
            'series', 'cancelled_at', 'cancellation_reason', 'answer_notice', 'notes',
            'rescheduled_from', 'source', 'created_by', 'created_by_name',
            'created_at', 'updated_at',
        )
        read_only_fields = (
            'id', 'end', 'status', 'series', 'cancelled_at', 'cancellation_reason',
            # Set by confirm/cancel, cleared by answer_told: never by an edit.
            'answer_notice',
            # Recorded by validate() when the start actually moves. A payload
            # that could set it could claim a booking was moved when it never was.
            'rescheduled_from',
            # Both are facts about how the row came to exist, recorded by the
            # server. A payload that could set them could dress a public request
            # up as a staff booking.
            'source', 'created_by',
            'created_at', 'updated_at',
        )

    def validate(self, attrs):
        tenant = self.context['request'].tenant
        # On a partial update the unchanged sides come from the instance.
        professional = attrs.get('professional') or getattr(self.instance, 'professional', None)
        service = attrs.get('service') or getattr(self.instance, 'service', None)
        start = attrs.get('start') or getattr(self.instance, 'start', None)

        end = start + service.duration
        attrs['end'] = end

        # Only when the slot itself changes: editing the notes of a turn booked
        # before the hours were set must not start failing.
        if self.instance is None or (professional, service, start) != (
            self.instance.professional, self.instance.service, self.instance.start
        ):
            refuse_if_closed(tenant, professional, start, end)

        overlapping = (
            Appointment.objects.for_tenant(tenant)
            .filter(professional=professional, start__lt=end, end__gt=start)
            .exclude(status=Appointment.Status.CANCELLED)
        )
        if self.instance is not None:
            overlapping = overlapping.exclude(pk=self.instance.pk)
        if overlapping.exists():
            raise serializers.ValidationError(
                'This professional already has an appointment in that time range.'
            )

        # Only when the hour genuinely changes: a PATCH that sends the same
        # start, or none at all, is not a reschedule, and stamping it would put
        # a "was at 10:00" badge on a booking that has always been at 10:00.
        if self.instance is not None and start != self.instance.start:
            attrs['rescheduled_from'] = self.instance.start
            # The reminder for the OLD hour has already gone out, and
            # `reminder_sent_at` is what guarantees the sweep never revisits
            # this row -- so leaving it set would leave the professional holding
            # a notification for a time that no longer exists, permanently.
            # Clearing it puts the appointment back in front of the sweep, which
            # recomputes `start - lead` and notifies again at the new hour.
            attrs['reminder_sent_at'] = None

        self._check_capacity(attrs)
        return attrs


# --- The agenda's rows, built by hand -----------------------------------------
#
# What AppointmentSerializer returns for one turn, built directly instead of
# through DRF's field machinery: the agenda lists hundreds of turns, and
# walking 23 fields and two nested serializers per turn took ~90 ms of a
# week's ~260 against ~17 ms like this (loadtest/). Only the list uses it;
# writes, the detail and the OpenAPI schema keep AppointmentSerializer, which
# stays the contract. test_the_hand_built_rows_match_the_serializer pins the
# two together, so a field added there and not here fails a test, not a screen.
#
# ponytail: a plain function so a Ninja schema can wrap it in the planned
# DRF -> Ninja migration.

_datetime = serializers.DateTimeField().to_representation  # DRF's own format, 'Z' and all

# What rendering a turn reads past its own row: its three labels, then its
# roster with each attendee's billing. One list for the agenda, a series and
# its answer, so no reader of many turns can miss a relation and fall back to
# a query per attendee per turn (a 20-week series of four: 1355 queries).
TURN_RELATIONS = ('professional__user', 'service', 'created_by__user')
ROSTER_PREFETCHES = ('client_links__client', 'client_links__added_by__user', 'cash_entries')


def turn_prefetches(path='', near=None):
    """
    Every lookup above plus billing's, rooted at `path`, as prefetches: for
    turns that cannot be select_related -- a list already in hand, or turns
    reached through another relation. `near` as in billing.client_prefetches.
    """
    lookups = [f'{path}{one}' for one in TURN_RELATIONS + ROSTER_PREFETCHES]
    return lookups + billing.client_prefetches(f'{path}client_links__client__', near=near)


def _date(value):
    return value.isoformat()


def _period_row(period):
    return {
        'subscription': period.subscription.id, 'start': _date(period.start), 'end': _date(period.end),
        'name': period.name, 'amount': period.amount, 'due_date': _date(period.due_date),
        'overdue': period.overdue,
    }


def _attendee_row(link):
    state = billing.attendee_billing(link)
    phone = link.client.phone
    return {
        'id': str(link.client_id),
        'name': link.client.name,
        'phone': None if phone is None else str(phone),
        'notes': link.client.notes,
        'added_by': link.added_by_id,
        'added_by_name': link.added_by and link.added_by.display_name(),
        'attendance': link.attendance,
        'billing': {
            'state': state['state'],
            'amount': state['amount'],
            'owed_periods': [_period_row(period) for period in state['owed_periods']],
            'quota_used': state['quota_used'],
            'quota_total': state['quota_total'],
            'payment_method': state['payment_method'],
            'cash_entry': state['cash_entry'],
        },
    }


def appointment_row(appointment):
    """One turn exactly as AppointmentSerializer renders it, for the agenda list."""
    a = appointment
    return {
        'id': str(a.id),
        'professional': a.professional_id,
        'professional_name': a.professional.display_name(),
        'attendees': [_attendee_row(link) for link in a.client_links.all()],
        'service': a.service_id,
        'service_name': a.service.name,
        'service_price': a.service.price,
        'start': _datetime(a.start),
        'end': _datetime(a.end),
        'status': a.status,
        'capacity': a.capacity,
        'series': a.series_id,
        'cancelled_at': _datetime(a.cancelled_at),
        'cancellation_reason': a.cancellation_reason,
        'answer_notice': a.answer_notice,
        'notes': a.notes,
        'rescheduled_from': _datetime(a.rescheduled_from),
        'source': a.source,
        'created_by': a.created_by_id,
        'created_by_name': a.created_by and a.created_by.display_name(),
        'created_at': _datetime(a.created_at),
        'updated_at': _datetime(a.updated_at),
    }


class AppointmentSeriesSerializer(AppointmentTemplateMixin, serializers.ModelSerializer):
    """
    Books a whole arrangement at once: the rule, plus the appointment to repeat.

    The write side carries a booking's own fields (`professional`, `clients`,
    `service`, `start`, `capacity`, `notes`) because a series is not an object
    anybody wants for itself -- it is fifty bookings somebody wants, described
    once. `start` is the FIRST occurrence, instant included; everything after it
    reuses that wall-clock time on the days the rule picks.

    The read side answers with what actually landed: `appointments`, the
    `joined` subset of them that were somebody else's class already, and, just
    as importantly, `skipped`.
    """

    # All write-only: none of them is a column on the series, they describe the
    # booking to repeat. On the way out they are already on every occurrence in
    # `appointments`, with names attached, so echoing bare ids here would be the
    # same answer twice and a lookup for the reader either way.
    professional = serializers.PrimaryKeyRelatedField(
        queryset=Membership.objects.none(), write_only=True
    )
    clients = serializers.PrimaryKeyRelatedField(
        many=True, allow_empty=False, queryset=Client.objects.none(), write_only=True
    )
    service = serializers.PrimaryKeyRelatedField(
        queryset=Service.objects.none(), write_only=True
    )
    start = serializers.DateTimeField(write_only=True)
    capacity = serializers.IntegerField(min_value=1, required=False, write_only=True)
    notes = serializers.CharField(required=False, allow_blank=True, write_only=True)
    # {"2": "18:00"}: weekday (Monday is "0") to the time that day starts at.
    times = serializers.DictField(
        child=serializers.TimeField(format='%H:%M'), required=False,
    )

    # Everywhere this enrolment now belongs, whether the occurrence was created
    # for it or already existed. The caller asked to enrol somebody; the answer
    # is where that landed, and which half it landed by is what `joined` is for.
    appointments = AppointmentSerializer(many=True, read_only=True)
    # The days the rule asked for and the diary would not give: the professional
    # was already busy with something that is not this class. Reported instead of
    # failing the whole request, because a term of Mondays is not worth abandoning
    # over one clash in week five, and a receptionist told WHICH days to look at
    # can fix those in seconds.
    skipped = serializers.SerializerMethodField()
    # The subset of `appointments` that was already in the diary and took this
    # roster on instead of being created. Told apart from the rest so the UI can
    # say "added to 12 existing classes, created 4" -- two very different things
    # to a receptionist, and indistinguishable from `appointments` alone.
    joined = serializers.SerializerMethodField()

    class Meta:
        model = AppointmentSeries
        fields = (
            'id', 'professional', 'clients', 'service', 'start', 'capacity', 'notes',
            'frequency', 'interval', 'weekdays', 'times', 'until',
            'appointments', 'skipped', 'joined', 'created_at', 'updated_at',
        )
        read_only_fields = ('id', 'created_at', 'updated_at')

    @extend_schema_field(serializers.ListField(child=serializers.DateField()))
    def get_skipped(self, series):
        # Formatted here rather than left to the JSON renderer, so `.data` is
        # the wire format everywhere -- including for anything reading the
        # response without rendering it.
        return [day.isoformat() for day in getattr(series, 'skipped_days', [])]

    @extend_schema_field(serializers.ListField(child=serializers.DateField()))
    def get_joined(self, series):
        return [day.isoformat() for day in getattr(series, 'joined_days', [])]

    def validate_interval(self, interval):
        if interval < 1:
            raise serializers.ValidationError('Repeat at least every one week or month.')
        return interval

    def validate_weekdays(self, weekdays):
        if any(day < 0 or day > 6 for day in weekdays):
            raise serializers.ValidationError('Days run from 0 (Monday) to 6 (Sunday).')
        return sorted(set(weekdays))

    def validate(self, attrs):
        tenant = self.context['request'].tenant
        first = attrs['start'].astimezone(ZoneInfo(tenant.timezone)).date()

        if attrs['until'] < first:
            raise serializers.ValidationError(
                {'until': 'The series ends before its first appointment.'}
            )
        if attrs.get('weekdays') and attrs.get('frequency') == AppointmentSeries.Frequency.MONTHLY:
            raise serializers.ValidationError(
                {'weekdays': 'Only a weekly series repeats on chosen days.'}
            )

        attrs['times'] = self._times(attrs, first, attrs['start'].astimezone(ZoneInfo(tenant.timezone)).time())

        # Asked before anything is written, using an unsaved row purely as the
        # rule calculator. The generator caps itself, but a silent cap is a term
        # that quietly stops in August and nobody knows why until a client turns
        # up to a class that was never booked.
        planned = AppointmentSeries(
            frequency=attrs.get('frequency', AppointmentSeries.Frequency.WEEKLY),
            interval=attrs.get('interval', 1),
            weekdays=attrs.get('weekdays', []),
            until=attrs['until'],
        ).occurrence_dates(first)
        if len(planned) >= MAX_OCCURRENCES:
            raise serializers.ValidationError(
                {'until': f'That is more than {MAX_OCCURRENCES} appointments. '
                          'Book a shorter run and renew it.'}
            )

        # The first occurrence is the one somebody picked, so it is refused
        # outright; a later one landing on a holiday is skipped like a clash.
        refuse_if_closed(tenant, attrs['professional'], attrs['start'], attrs['start'] + attrs['service'].duration)

        self._check_capacity(attrs)
        return attrs

    @staticmethod
    def _times(attrs, first, first_time):
        times = attrs.get('times') or {}
        if not times:
            return {}
        if attrs.get('frequency') == AppointmentSeries.Frequency.MONTHLY:
            raise serializers.ValidationError({'times': 'Only a weekly series has a time per day.'})
        days = attrs.get('weekdays') or [first.weekday()]
        if any(not key.isdigit() or int(key) not in days for key in times):
            raise serializers.ValidationError({'times': 'Every day given a time must be one of the weekdays.'})
        # `start` is the occurrence somebody picked; its own day saying another
        # hour is two answers to one question.
        if times.get(str(first.weekday()), first_time) != first_time:
            raise serializers.ValidationError({'times': "The first day's time must be the start's."})
        return {key: value.isoformat(timespec='minutes') for key, value in times.items()}

    def create(self, validated_data):
        """
        Materialise the arrangement.

        Each occurrence is inserted in a savepoint of its own so one clash
        cannot take the rest of the term with it -- and a clash IS expected:
        the exclusion constraint is the only thing that knows the professional's
        diary, and it answers one insert at a time. A clash that turns out to be
        the same class at the same hour is enrolled into rather than skipped.
        """
        tenant = self.context['request'].tenant
        booking = {
            key: validated_data.pop(key)
            for key in ('professional', 'service', 'start', 'clients')
        }
        booking['capacity'] = validated_data.pop(
            'capacity', Appointment._meta.get_field('capacity').default
        )
        booking['notes'] = validated_data.pop('notes', '')
        # Who booked the term, on every turn it makes: the one-off booking
        # records it too, and without it whoever booked a class never hears
        # that a teammate changed it (notify.CREATOR).
        booking['created_by'] = self.context['request'].membership

        series = AppointmentSeries.objects.create(tenant=tenant, **validated_data)

        # The wall-clock time, in the tenant's zone, is what repeats. Rebuilding
        # each start from a local date plus that time is what keeps a 07:00 class
        # at 07:00 after the clocks move; adding seven days to a UTC instant
        # would quietly shift half the term by an hour.
        zone = ZoneInfo(tenant.timezone)
        local_first = booking['start'].astimezone(zone)
        booked, joined, skipped = [], [], []
        joined_into = []
        closed = opening_check(
            tenant, booking['professional'], booking['start'],
            datetime.combine(series.until, local_first.time()).replace(tzinfo=zone) + timedelta(days=1),
        )

        for day in series.occurrence_dates(local_first.date()):
            start = datetime.combine(day, series.time_for(day, local_first.time())).replace(tzinfo=zone)
            if closed(start, start + booking['service'].duration):
                skipped.append(day)
                continue
            appointment = self._book(series, booking, start)
            if appointment is None:
                appointment = self._join(series, booking, start)
                if appointment is not None:
                    joined.append(day)
                    joined_into.append(appointment)
            (booked if appointment is not None else skipped).append(appointment or day)

        if not booked:
            # Nothing landed at all -- neither created nor joined -- so there is
            # no arrangement, only a row claiming one. Rolled back rather than
            # returned as an empty success nobody would read. A term that joined
            # every one of its dates is not this case: the client is enrolled in
            # every class they asked for, which is the whole point.
            series.delete()
            raise serializers.ValidationError(
                'Every date in this series clashes with an existing appointment.'
            )

        series.skipped_days = skipped
        series.joined_days = joined
        series.appointments_created = booked
        series.appointments_joined = joined_into
        return series

    @staticmethod
    def _book(series, booking, start):
        """The occurrence, or None if the professional was already busy then."""
        try:
            with transaction.atomic():
                appointment = Appointment.objects.create(
                    tenant=series.tenant,
                    series=series,
                    professional=booking['professional'],
                    service=booking['service'],
                    start=start,
                    end=start + booking['service'].duration,
                    capacity=booking['capacity'],
                    notes=booking['notes'],
                    created_by=booking['created_by'],
                )
                AppointmentClient.objects.bulk_create(
                    AppointmentClient(
                        appointment=appointment, client=client, series=series, added_by=booking['created_by'],
                    )
                    for client in booking['clients']
                )
        except IntegrityError as exc:
            # By constraint name: any other integrity failure here is a real
            # fault and must keep surfacing as one.
            if 'no_overlap_per_professional' not in str(exc):
                raise
            return None
        return appointment

    @staticmethod
    def _join(series, booking, start):
        """
        The class already in the diary at that hour, now carrying this roster --
        or None if the clash was a real one.

        A recurring slot in a group business is ONE class, not one class per
        client: the second person to want Mondays at 11:00 is enrolling, not
        double-booking. Without this the whole term comes back as `skipped` and
        the receptionist adds them by hand, occurrence by occurrence.

        Only an exact match is a class. `start` must be equal to the second,
        because a partial overlap is the appointment next door running long, and
        the service must match, because two different things cannot happen in the
        same room at once whatever the hour says. Only SCHEDULED qualifies:
        joining a `pending` request would put a paying client into a booking the
        shop has not accepted, and a `completed` or `cancelled` one is not a
        class anybody can still walk into.

        Nothing on the existing appointment is rewritten -- not `capacity`, not
        `notes`. It belongs to whoever booked it; an enrolment asks for a place
        in it, and the class's own ceiling is what decides whether there is one.
        """
        existing = Appointment.objects.filter(
            tenant=series.tenant,
            professional=booking['professional'],
            service=booking['service'],
            start=start,
            status=Appointment.Status.SCHEDULED,
        ).first()
        if existing is None:
            return None

        # Anyone already on the roster is not joining again -- inserting them
        # would only hit `unique_client_per_appointment` and lose the others in
        # the same statement. Dropping them also keeps the head count honest:
        # they are already inside the ceiling, not on top of it. If that empties
        # the list the join still succeeded, because the end state asked for --
        # these clients in this class -- already holds.
        enrolled = set(existing.client_links.values_list('client_id', flat=True))
        joining = [client for client in booking['clients'] if client.pk not in enrolled]
        if len(enrolled) + len(joining) > existing.capacity:
            return None

        try:
            # Its own savepoint because the row that blocked the insert can be
            # cancelled, filled or moved between that failure and this lookup,
            # and a term of Mondays must not die of one lost race.
            with transaction.atomic():
                AppointmentClient.objects.bulk_create(
                    AppointmentClient(
                        appointment=existing, client=client, series=series, added_by=booking['created_by'],
                    )
                    for client in joining
                )
        except IntegrityError:
            return None
        return existing

    def to_representation(self, series):
        # create() already holds the rows it made, in order, and re-reading them
        # would only risk showing a different set. Handed to the relation as its
        # prefetched rows, so `appointments` is rendered once, from these: it
        # used to be rendered from the bare relation first and then replaced.
        made = getattr(series, 'appointments_created', None)
        if made:
            prefetch_related_objects(made, *turn_prefetches(near=(made[0].start, made[-1].end)))
            series._prefetched_objects_cache = {'appointments': made}
        return super().to_representation(series)


class MovedFollowingSerializer(serializers.Serializer):
    """
    What a forward move actually did: the occurrences that took the new hour,
    and the days that would not, because the professional was already booked
    then. Declared so the schema says so instead of promising a bare list.
    """

    appointments = AppointmentSerializer(many=True, read_only=True)
    skipped = serializers.ListField(child=serializers.DateField(), read_only=True)


class DayLoadSerializer(serializers.Serializer):
    """
    One local day of the agenda as two numbers, for callers that need to know
    how full a stretch of days is without being sent every slot on it.

    Declared rather than answered as a bare dict for the same reason
    MovedFollowingSerializer is: the schema has to promise the shape, or the
    generated client types it as an unknown object and every reader guesses.
    """

    date = serializers.DateField(read_only=True)
    count = serializers.IntegerField(read_only=True)
    # A union of the day's bookings, never their sum -- see workload.daily_load.
    # Named for what it measures so nobody reads it as capacity sold.
    busy_minutes = serializers.IntegerField(read_only=True)


class RescheduleFollowingSerializer(serializers.Serializer):
    """
    Body of the "this one and the following" move: the new wall-clock time, and
    optionally who attends from now on.

    A time and not a datetime: what moves is the hour of a recurring class, on
    each occurrence's own day. Sending an instant would ask which day it belongs
    to and answer nothing about the other forty.
    """

    time = serializers.TimeField()
    professional = serializers.PrimaryKeyRelatedField(
        queryset=Membership.objects.none(), required=False
    )

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        tenant = getattr(self.context.get('request'), 'tenant', None)
        if tenant is not None:
            self.fields['professional'].queryset = Membership.professionals_for(tenant)


class RosterFollowingSerializer(serializers.Serializer):
    """
    Body of "this one and the following" for the roster: who joins every later
    occurrence of the arrangement, and who leaves it. The view decides, per
    occurrence, whether the change fits.
    """

    add = serializers.PrimaryKeyRelatedField(queryset=Client.objects.none(), many=True, required=False)
    remove = serializers.PrimaryKeyRelatedField(queryset=Client.objects.none(), many=True, required=False)
    scope = serializers.ChoiceField(choices=SCOPES, required=False)

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        tenant = getattr(self.context.get('request'), 'tenant', None)
        if tenant is not None:
            self.fields['add'].child_relation.queryset = Client.objects.for_tenant(tenant)
            self.fields['remove'].child_relation.queryset = Client.objects.for_tenant(tenant)

    def validate(self, attrs):
        if not attrs.get('add') and not attrs.get('remove'):
            raise serializers.ValidationError('Nobody to add or remove.')
        return attrs


class ClientDetailSerializer(ClientSerializer):
    """
    The client file, which is the list row plus its money header.

    A subclass rather than a field on ClientSerializer because the summary
    costs a few queries per client -- subscriptions, the periods paid -- and
    the client LIST is fifty rows a page that only needs names. The detail,
    create and update responses carry it; the list does not.
    """

    billing_summary = serializers.SerializerMethodField()

    class Meta(ClientSerializer.Meta):
        fields = (*ClientSerializer.Meta.fields, 'billing_summary')

    @extend_schema_field(BillingSummarySerializer)
    def get_billing_summary(self, client):
        return BillingSummarySerializer(billing.billing_summary(client)).data


class PlanSerializer(TenantUniqueNameMixin, serializers.ModelSerializer):
    """
    A line of the catalogue. `archived` is how a plan is retired: it leaves the
    picker and keeps every subscription already on it.
    """

    class Meta:
        model = Plan
        fields = (
            'id', 'name', 'price', 'sessions_per_period', 'categories', 'archived',
            'created_at', 'updated_at',
        )
        read_only_fields = ('id', 'created_at', 'updated_at')

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        tenant = getattr(self.context.get('request'), 'tenant', None)
        if tenant is not None:
            # TenantOwnedMixin, rule 2: the join table would happily hold
            # another tenant's category.
            self.fields['categories'].child_relation.queryset = Category.objects.for_tenant(tenant)


class PickablePlanMixin:
    def validate_plan(self, plan):
        if plan.archived:
            raise serializers.ValidationError('This plan is archived and cannot be picked.', code='plan_archived')
        return plan


class SubscriptionSerializer(PickablePlanMixin, serializers.ModelSerializer):
    """
    A client on a plan. Created here; after that it only ever ends or changes
    plan, through their own actions, because rewriting the start date or the
    plan of a running subscription would rewrite periods already owed or paid.

    `start_date` may be omitted: it then follows the business's rule (next 1st
    or today, billing.default_start_date). `end_date` is never written here --
    a subscription is born open.
    """

    plan_name = serializers.CharField(source='plan.name', read_only=True)
    # Effective price: the override when there is one, else the plan's.
    price = serializers.IntegerField(read_only=True)
    start_date = serializers.DateField(required=False)

    class Meta:
        model = Subscription
        fields = (
            'id', 'client', 'plan', 'plan_name', 'price_override', 'price',
            'start_date', 'end_date', 'created_at', 'updated_at',
        )
        read_only_fields = ('id', 'end_date', 'created_at', 'updated_at')

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        tenant = getattr(self.context.get('request'), 'tenant', None)
        if tenant is not None:
            self.fields['client'].queryset = Client.objects.for_tenant(tenant)
            self.fields['plan'].queryset = Plan.objects.for_tenant(tenant)

    def validate(self, attrs):
        tenant = self.context['request'].tenant
        start = attrs.setdefault('start_date', billing.default_start_date(tenant))
        # A new subscription is open, so ANY other one that has not ended
        # before this starts overlaps it -- including one that starts later.
        # The partial unique constraint only sees two open rows at once; this
        # is what sees closed ranges too.
        clash = Subscription.objects.for_tenant(tenant).filter(client=attrs['client']).exclude(
            end_date__lt=start
        )
        if clash.exists():
            raise serializers.ValidationError(
                'This client already has a subscription running in that time.',
                code='subscription_overlap',
            )
        return attrs


class SubscriptionEndSerializer(serializers.Serializer):
    """Omit `end_date` to end on the last day of the last paid period."""

    end_date = serializers.DateField(required=False)


class SubscriptionSkipPeriodSerializer(serializers.Serializer):
    """The start date of the owed period to drop, as `Period.start` gives it."""

    period = serializers.DateField()


class SubscriptionChangePlanSerializer(PickablePlanMixin, serializers.Serializer):
    plan = serializers.PrimaryKeyRelatedField(queryset=Plan.objects.none())
    price_override = serializers.IntegerField(min_value=0, required=False, allow_null=True)

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        tenant = getattr(self.context.get('request'), 'tenant', None)
        if tenant is not None:
            self.fields['plan'].queryset = Plan.objects.for_tenant(tenant)


class DefaultStartSerializer(serializers.Serializer):
    start_date = serializers.DateField()


class ChargeAllSerializer(serializers.Serializer):
    """Body of "Cobrar todo": only how the money arrived and when."""

    # Required: assuming cash would write a figure nobody said.
    payment_method = serializers.ChoiceField(choices=CashEntry.PaymentMethod.choices)
    # The day the money arrived. Omitted, today in the business's calendar.
    occurred_on = serializers.DateField(required=False)
    # Where it lands while Caja is on. Omitted, the caja its method maps to, so an
    # installed PWA keeps working. With Caja off it is ignored.
    caja = serializers.IntegerField(required=False)


class ChargeAllResultSerializer(serializers.Serializer):
    # Periods oldest first, then turns oldest first.
    entries = CashEntrySerializer(many=True)
    total = serializers.IntegerField()


class ChargePeriodsSerializer(ChargeAllSerializer):
    """
    Body of charging plan periods: how many, oldest owed first and on into the
    future if the client pays ahead. Each period is charged at its own
    effective price; there is no amount to send.
    """

    # Two years ahead is already a client paying for something nobody can
    # promise; past that it is a typo.
    count = serializers.IntegerField(min_value=1, max_value=24, default=1)


class ChargeTurnSerializer(serializers.Serializer):
    """
    Body of charging one attendee for one turn. `amount` defaults to what the
    billing state says and may be edited by an owner or admin -- a discount at
    the counter is recorded as it happened. Anyone may type it for a turn with
    no price, where there is nothing to edit.
    """

    client = serializers.UUIDField()
    amount = serializers.IntegerField(min_value=1, required=False)
    payment_method = serializers.ChoiceField(choices=CashEntry.PaymentMethod.choices)
    occurred_on = serializers.DateField(required=False)
    caja = serializers.IntegerField(required=False)
