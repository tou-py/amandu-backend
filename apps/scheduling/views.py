from collections import defaultdict
from datetime import datetime, timedelta
from types import SimpleNamespace
from zoneinfo import ZoneInfo

from django.core.exceptions import ValidationError as DjangoValidationError
from django.db import IntegrityError, transaction
from django.db.models import OuterRef, Q, Subquery
from django.db.models.functions import Now
from django.utils import timezone
from rest_framework.decorators import action
from rest_framework.exceptions import APIException, PermissionDenied, ValidationError
from rest_framework.response import Response

from drf_spectacular.types import OpenApiTypes
from drf_spectacular.utils import OpenApiParameter, extend_schema, extend_schema_view
from rest_framework import mixins, status, viewsets
from rest_framework.pagination import PageNumberPagination
from rest_framework.permissions import SAFE_METHODS, IsAuthenticated
from rest_framework.views import APIView

# Safe in this direction only: accounting names scheduling by string and never
# imports its views, so there is no cycle to make here. Imported at all because
# charging a turn or a plan period IS filing a cash entry: the payment and the
# book are one row, so they cannot disagree.
from apps.accounting.cajas import caja_for_income
from apps.accounting.models import CashEntry
from apps.accounting.serializers import CashEntrySerializer
from apps.accounts.models import Membership
from apps.commons import images
from apps.commons.errors import Refused
from apps.commons.mixins import NoHeuristicCacheMixin
from apps.scheduling import billing
from apps.scheduling import notify
from apps.scheduling.availability import opening_check
from apps.scheduling.models import (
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
from apps.scheduling.permissions import ManagesService, OwnsAppointmentOrActsForTheTeam
from apps.scheduling.serializers import (
    ROSTER_PREFETCHES,
    TURN_RELATIONS,
    appointment_row,
    turn_prefetches,
    AppointmentCancelSerializer,
    AppointmentSeriesSerializer,
    AppointmentSerializer,
    AttendanceSerializer,
    CategorySerializer,
    ChargeAllResultSerializer,
    ChargeAllSerializer,
    ChargePeriodsSerializer,
    ChargeTurnSerializer,
    ClientDetailSerializer,
    ClientFieldSerializer,
    ClientSerializer,
    DayLoadSerializer,
    DefaultStartSerializer,
    JoinSerializer,
    MovedFollowingSerializer,
    PlanSerializer,
    ProfessionalSerializer,
    ReceivablesSerializer,
    RescheduleFollowingSerializer,
    RosterFollowingSerializer,
    SubscriptionChangePlanSerializer,
    SubscriptionEndSerializer,
    SubscriptionSerializer,
    SubscriptionSkipPeriodSerializer,
    ServiceSerializer,
    refuse_if_closed,
    TimeOffSerializer,
    VisitSerializer,
    WeekSerializer,
    WorkScheduleSerializer,
)
from apps.scheduling.workload import daily_load
from apps.tenancy.permissions import HasActiveMembership, HasCobros, IsTenantAdmin, IsTenantCoordinator
from apps.tenancy.viewsets import TenantScopedModelViewSet


class Overlaps(APIException):
    """
    409, not the serializer's 400: nothing was wrong with the request when it was
    made. validate() looked and the slot WAS free -- another transaction took it
    between that look and this insert. That is state, not input, which is the
    same distinction Referenced draws for a protected delete.

    Deliberately the same sentence the serializer raises when it does see the
    clash: one rule, one message, whichever of the two paths gets there first.
    The frontend matches on that text (errors.ts, translateAppointment), so a
    reword here has to be made in both places.
    """

    status_code = status.HTTP_409_CONFLICT
    default_detail = 'This professional already has an appointment in that time range.'
    default_code = 'overlaps'


class AlreadyPaid(APIException):
    """
    409 for the payment that lost a race: validation saw the period or the turn
    unpaid, and by the INSERT somebody else had charged it. The partial unique
    constraints on CashEntry are what decide; this is how that reads.
    """

    status_code = status.HTTP_409_CONFLICT
    default_detail = 'This has already been paid.'
    default_code = 'already_paid'


def _file_payments(entries, caja=None):
    """
    Insert payments as one fact, turning a lost race into AlreadyPaid. Every path
    that takes money comes through here, so all of them land in a caja.
    """
    for entry in entries:
        billing.refuse_future_day(entry.occurred_on, entry.tenant)
        entry.caja = caja_for_income(entry.tenant, entry.payment_method, entry.occurred_on, caja)
    try:
        with transaction.atomic():
            for entry in entries:
                entry.save()
    except IntegrityError as exc:
        if 'one_live_payment_per' not in str(exc):
            raise
        raise AlreadyPaid() from exc
    return entries


def _period_payment(request, client, period, body):
    return CashEntry(
        tenant=request.tenant,
        kind=CashEntry.Kind.INCOME,
        amount=period.amount,
        occurred_on=body.get('occurred_on', billing.local_today(request.tenant)),
        concept=billing.concept_for_period(client, period),
        payment_method=body['payment_method'],
        client=client,
        recorded_by=request.user,
        subscription=period.subscription,
        period=period.start,
    )


def _turn_payment(request, client, appointment, amount, body):
    return CashEntry(
        tenant=request.tenant,
        kind=CashEntry.Kind.INCOME,
        amount=amount,
        occurred_on=body.get('occurred_on', billing.local_today(request.tenant)),
        concept=billing.concept_for_turn(client, appointment),
        payment_method=body['payment_method'],
        appointment=appointment,
        client=client,
        recorded_by=request.user,
    )


def _admin_only(request, what, code):
    """
    The price layers above a charge are the owner's (plan, override, service
    price), so the front desk takes money at those prices but does not set one.
    """
    if not IsTenantAdmin().has_permission(request, None):
        raise PermissionDenied(f'Only an owner or admin may {what}.', code)


class ClientViewSet(TenantScopedModelViewSet):
    """The client file: who they are, whatever this tenant asks about them, and
    every appointment they have ever been on the roster of."""

    queryset = Client.objects.all()
    serializer_class = ClientSerializer

    def get_queryset(self):
        # The last visit: a turno that already started, was neither cancelled
        # nor left an unanswered request, and that the client did not miss.
        # Unmarked attendance counts: most turnos are never marked, and a
        # regular must not read as gone because nobody ticked a box.
        #
        # Computed on every read, never stored: a stored date needs every move,
        # cancel and attendance mark to keep it true. A subquery and not
        # Max(): an aggregate GROUPs BY, and Django drops Meta.ordering from a
        # grouped query, so the list would stop coming in name order.
        visits = (
            AppointmentClient.objects.filter(client=OuterRef('pk'), appointment__start__lte=Now())
            .exclude(appointment__status__in=(Appointment.Status.CANCELLED, Appointment.Status.PENDING))
            .exclude(attendance=AppointmentClient.Attendance.NO_SHOW)
            .order_by('-appointment__start')
            .values('appointment__start')[:1]
        )
        return super().get_queryset().annotate(last_visit=Subquery(visits))

    def get_permissions(self):
        """
        Anyone in the tenant files and edits clients -- that is the front desk's
        job. Erasing one is owner/admin: it is the only write here that cannot be
        undone, and it takes the notes and custom answers with it.

        A client on any appointment's roster is never erased at all, whoever
        asks: AppointmentClient is PROTECT, and the base turns that into a 409.
        """
        permissions = super().get_permissions()
        if self.request.method == 'DELETE':
            permissions.append(IsTenantAdmin())
        # Taking money and reading what was paid are Cobros, not the file.
        if self.action in ('charge_periods', 'charge_all', 'payments'):
            permissions.append(HasCobros())
        return permissions

    def perform_update(self, serializer):
        # A running plan keeps owing every month, and a hidden client is one
        # nobody chases: the plan is ended first, on purpose, by a person.
        client = serializer.instance
        if serializer.validated_data.get('active') is False and client.subscriptions.filter(
            end_date__isnull=True
        ).exists():
            raise Refused(
                "End this client's plan before deactivating them.", 'client_on_plan', status.HTTP_409_CONFLICT
            )
        super().perform_update(serializer)

    def get_serializer_class(self):
        # The list is names; the file carries its money header (see
        # ClientDetailSerializer for why the list does not).
        return ClientSerializer if self.action == 'list' else ClientDetailSerializer

    @extend_schema(request=ChargePeriodsSerializer, responses={201: CashEntrySerializer(many=True)})
    # pagination_class=None for the schema's sake, as on `summary`: without it
    # the many=True answer is described as a paged envelope it never is.
    @action(detail=True, methods=['post'], url_path='charge-periods', pagination_class=None)
    def charge_periods(self, request, pk=None):
        """
        Take payment for plan periods: the oldest owed first, and on into future
        months when the client pays ahead. One cash entry per period, each at
        that period's effective price, all or none.

        No role check, deliberately: taking a client's monthly fee is what the
        front desk is there to do. Undoing it is not -- see the void action.
        """
        client = self.get_object()
        body = ChargePeriodsSerializer(data=request.data)
        body.is_valid(raise_exception=True)
        today = billing.local_today(request.tenant)
        with transaction.atomic():
            # Locked like charge-all, so a plan change or an end cannot move the
            # subscription's dates between reading its periods and paying them.
            client = Client.objects.select_for_update().get(pk=client.pk)
            periods = billing.periods_to_charge(client, body.validated_data['count'], today)
            if len(periods) < body.validated_data['count']:
                raise Refused(
                    'This client does not have that many periods left to pay.', 'not_enough_periods'
                )
            entries = _file_payments([
                _period_payment(request, client, period, body.validated_data) for period in periods
            ], body.validated_data.get('caja'))
        return Response(CashEntrySerializer(entries, many=True).data, status=status.HTTP_201_CREATED)

    @extend_schema(request=ChargeAllSerializer, responses={201: ChargeAllResultSerializer})
    @action(detail=True, methods=['post'], url_path='charge-all')
    def charge_all(self, request, pk=None):
        """
        "Cobrar todo": every owed period and every unpaid turn on the client
        file's billing summary, in one go -- exactly its `total`, all of it or
        none of it. Nothing owed is a 409 `nothing_to_charge`.

        The client row is locked first, so a double tap waits for the first
        charge and then finds nothing left; a period or turn charged from
        another screen in between trips the payment constraints, and the whole
        charge is refused as `already_paid`.
        """
        client = self.get_object()
        body = ChargeAllSerializer(data=request.data)
        body.is_valid(raise_exception=True)
        with transaction.atomic():
            client = Client.objects.select_for_update().get(pk=client.pk)
            summary = billing.billing_summary(client)
            turns = Appointment.objects.select_related('service', 'tenant', 'professional__user').in_bulk(
                [turn['appointment'] for turn in summary['unpaid_turns']]
            )
            entries = [
                _period_payment(request, client, period, body.validated_data)
                for period in summary['owed_periods']
            ] + [
                _turn_payment(request, client, turns[turn['appointment']], turn['amount'], body.validated_data)
                for turn in summary['unpaid_turns']
            ]
            if not entries:
                raise Refused('This client owes nothing.', 'nothing_to_charge', status.HTTP_409_CONFLICT)
            _file_payments(entries, body.validated_data.get('caja'))
        return Response(
            ChargeAllResultSerializer({'entries': entries, 'total': summary['total']}).data,
            status=status.HTTP_201_CREATED,
        )

    @extend_schema(responses=CashEntrySerializer(many=True))
    @action(detail=True, methods=['get'])
    def payments(self, request, pk=None):
        """
        Everything this client has paid, voided payments included and marked:
        a void is a reversal on the record, not an erasure. Most recent first,
        paginated like the timeline.
        """
        client = self.get_object()
        entries = CashEntry.objects.for_tenant(request.tenant).filter(client=client).select_related('recorded_by', 'client')
        page = self.paginate_queryset(entries)
        serializer = CashEntrySerializer(page if page is not None else entries, many=True)
        if page is not None:
            return self.get_paginated_response(serializer.data)
        return Response(serializer.data)

    @extend_schema(responses=VisitSerializer(many=True))
    @action(detail=True, methods=['get'])
    def timeline(self, request, pk=None):
        """
        This client's visits, most recent first, with what was written down on
        each one. Future bookings included: the receptionist opening the file
        wants to know the next appointment as much as the last one.

        A read over rows that already exist -- no new storage. What a visit note
        is today is `Appointment.notes`, one text field per slot, shared by the
        group in it. A note per person, with an author and its own timestamp,
        stays deferred until somebody needs to know who wrote what.

        Paginated: a client of three years has hundreds of these.
        """
        client = self.get_object()
        visits = (
            AppointmentClient.objects
            # Scoped by BOTH sides on purpose. get_object() already proved the
            # client is this tenant's, but a relation traversed from here reaches
            # the appointment table unscoped (TenantOwnedMixin, rule 3), and this
            # is a client file -- the one place a leak would be read as history.
            .filter(client=client, appointment__tenant=request.tenant)
            .select_related('appointment__service', 'appointment__professional__user')
            .order_by('-appointment__start')
        )
        page = self.paginate_queryset(visits)
        serializer = VisitSerializer(page if page is not None else visits, many=True)
        if page is not None:
            return self.get_paginated_response(serializer.data)
        return Response(serializer.data)


class ClientFieldViewSet(TenantScopedModelViewSet):
    """
    What this tenant asks about its clients, over and above name and phone.

    Reading is open to any active membership -- the client form cannot be drawn
    without it -- while defining, renaming and removing a field is an owner/admin
    decision: it reshapes the form for the whole business, and a delete throws
    away every answer already given.
    """

    queryset = ClientField.objects.all()
    serializer_class = ClientFieldSerializer
    # Bounded by how many questions a business asks about a client, and read to
    # build a form, so a second page would render half of it.
    pagination_class = None

    def get_permissions(self):
        permissions = super().get_permissions()
        if self.request.method not in SAFE_METHODS:
            permissions.append(IsTenantAdmin())
        return permissions

    def perform_destroy(self, instance):
        """
        Take the answers with the question.

        Left behind, they are keys no definition explains: ClientSerializer
        rejects unknown keys, so every later edit of those clients would 400 on
        data the operator never typed and cannot see. Deleting a field is
        deliberate and rare, and it has to leave the files consistent.

        ponytail: one UPDATE per client holding the key. `has_key` keeps that to
        the clients actually affected; batch it if a tenant ever has enough of
        them for this to be felt.
        """
        with transaction.atomic():
            holders = Client.objects.for_tenant(instance.tenant).filter(
                custom_data__has_key=instance.key
            )
            for client in holders:
                del client.custom_data[instance.key]
                client.save(update_fields=['custom_data', 'updated_at'])
            super().perform_destroy(instance)


class AppointmentSeriesViewSet(
    mixins.CreateModelMixin,
    mixins.RetrieveModelMixin,
    mixins.ListModelMixin,
    viewsets.GenericViewSet,
):
    """
    Recurring arrangements: every Monday and Wednesday at seven, a control every
    six months.

    Create only, plus reading back what a rule produced. There is deliberately
    no update and no delete here, and that is the design rather than a gap: the
    appointments are the truth and the rule is a record of what was asked for.
    Changing the arrangement means acting on the bookings -- `cancel` with a
    scope and `reschedule-following` on an occurrence -- so that a rewritten rule can
    never disagree with the diary anybody is actually reading.
    """

    permission_classes = (IsAuthenticated, HasActiveMembership)
    queryset = AppointmentSeries.objects.all()
    serializer_class = AppointmentSeriesSerializer

    def get_queryset(self):
        # Every turn renders its roster and billing: without all of these a
        # 20-week class of four took 300 queries to open.
        return (
            super().get_queryset().for_tenant(self.request.tenant)
            .prefetch_related(*turn_prefetches('appointments__'))
        )

    def perform_create(self, serializer):
        series = serializer.save()
        actor = self.request.membership
        # One row for the whole run, pointing at its first occurrence -- for the
        # turns it created and, apart, for the classes it joined: a client added
        # to somebody else's class is a roster change to that class, and its
        # professional and whoever booked it must hear who came in.
        joined = series.appointments_joined
        created = [one for one in series.appointments_created if one not in joined]
        if created:
            notify.notify(notify.BOOKED, appointment=created[0], actor=actor)
        if joined:
            notify.notify(
                notify.CHANGED, appointment=joined[0], actor=actor,
                detail=notify.roster_detail([], serializer.validated_data['clients']),
            )


class CategoryViewSet(TenantScopedModelViewSet):
    queryset = Category.objects.all()
    serializer_class = CategorySerializer


class ServiceViewSet(TenantScopedModelViewSet):
    """The catalogue. Anyone adds to it; staff change only what they added."""

    permission_classes = (*TenantScopedModelViewSet.permission_classes, ManagesService)
    queryset = Service.objects.all()
    serializer_class = ServiceSerializer

    def perform_create(self, serializer):
        serializer.save(tenant=self.request.tenant, created_by=self.request.membership)

    def perform_destroy(self, instance):
        # After the delete went through: a service still booked raises Referenced
        # first and keeps its image.
        super().perform_destroy(instance)
        for key in (instance.image_key, instance.image_2_key, instance.image_3_key):
            images.discard(key)


class PlanViewSet(TenantScopedModelViewSet):
    """
    The catalogue of monthly plans. Read by anyone in the tenant -- the front
    desk subscribes clients from it -- and priced only by owner/admin, so the
    prices stay the owner's.

    A plan in use cannot be deleted (Subscription.plan is PROTECT, so a 409);
    it is archived instead, with a PATCH of `archived`.
    """

    queryset = Plan.objects.prefetch_related('categories')
    serializer_class = PlanSerializer
    # A catalogue, read whole to fill a picker: a second page would hide plans.
    pagination_class = None

    def get_permissions(self):
        permissions = super().get_permissions()
        permissions.append(HasCobros())
        if self.request.method not in SAFE_METHODS:
            permissions.append(IsTenantAdmin())
        return permissions


@extend_schema_view(
    list=extend_schema(
        parameters=[OpenApiParameter('client', OpenApiTypes.UUID, description="Only this client's.")],
    ),
)
class SubscriptionViewSet(
    mixins.CreateModelMixin,
    mixins.RetrieveModelMixin,
    mixins.ListModelMixin,
    mixins.DestroyModelMixin,
    viewsets.GenericViewSet,
):
    """
    Clients on plans. Created here, then only ended or moved to another plan,
    each through its own action: there is deliberately no update, because
    editing the start date or the plan of a running subscription would rewrite
    periods that were already owed or paid.

    Deleting is for a plan given by mistake: it goes as if it never existed,
    which is only true while nothing was paid on it -- `subscription_paid`
    otherwise, and the payment is voided first.

    Any member: subscribing, ending and changing plan are front-desk work.
    """

    permission_classes = (IsAuthenticated, HasActiveMembership, HasCobros)
    queryset = Subscription.objects.select_related('plan')
    serializer_class = SubscriptionSerializer
    # A client has a handful over its whole life; the list is read per client.
    pagination_class = None

    def get_queryset(self):
        rows = super().get_queryset().for_tenant(self.request.tenant)
        client = self.request.query_params.get('client')
        if client:
            rows = rows.filter(client_id=client)
        return rows

    def perform_create(self, serializer):
        if serializer.validated_data.get('price_override') is not None:
            _admin_only(self.request, 'override the price', 'price_override_forbidden')
        self._save_or_conflict(lambda: serializer.save(tenant=self.request.tenant))

    @transaction.atomic
    def perform_destroy(self, instance):
        # Under the client's lock, like end and change-plan, so a payment cannot
        # land between the check and the delete.
        Client.objects.select_for_update().get(pk=instance.client_id)
        if instance.cash_entries.filter(voided_at__isnull=True).exists():
            raise Refused(
                'Payments were taken on this subscription; void them first.',
                'subscription_paid',
                status.HTTP_409_CONFLICT,
            )
        instance.delete()

    @staticmethod
    def _save_or_conflict(save):
        """The serializer looked for a running subscription; the constraint decides."""
        try:
            with transaction.atomic():
                return save()
        except IntegrityError as exc:
            if 'one_open_subscription_per_client' not in str(exc):
                raise
            raise Refused('This client already has a subscription running in that time.', 'subscription_overlap')

    @extend_schema(responses=DefaultStartSerializer)
    @action(detail=False, methods=['get'], url_path='default-start')
    def default_start(self, request):
        """
        The start date a new subscription gets when none is sent, by the
        business's rule -- so the form can prefill it. Here rather than read off
        the business settings because those are the owner's, and the front desk
        is who subscribes.
        """
        return Response(DefaultStartSerializer({'start_date': billing.default_start_date(request.tenant)}).data)

    def _locked(self):
        """
        This subscription, read under its client's row lock -- the lock
        charge-periods and charge-all take -- so a payment cannot land between
        reading what is paid and moving the end date. Call inside atomic().
        """
        subscription = self.get_object()
        Client.objects.select_for_update().get(pk=subscription.client_id)
        subscription.refresh_from_db()
        if subscription.end_date is not None:
            raise Refused('This subscription has already ended.', 'subscription_ended', status.HTTP_409_CONFLICT)
        return subscription

    @extend_schema(request=SubscriptionEndSerializer, responses=SubscriptionSerializer)
    @action(detail=True, methods=['post'])
    @transaction.atomic
    def end(self, request, pk=None):
        """
        Stop a running subscription. `end_date` is the last day covered; left
        out, it is the last day of the last paid period, so ending a plan the
        client stopped paying does not invent the months since as debt. A
        subscription nothing was ever paid on has no such day, and needs one
        named. A day before that one would drop periods already paid for, and
        is refused as `prepaid_periods`.
        """
        subscription = self._locked()
        body = SubscriptionEndSerializer(data=request.data)
        body.is_valid(raise_exception=True)
        paid_end = billing.last_paid_end(subscription)
        end = body.validated_data.get('end_date') or paid_end
        if end is None:
            raise Refused(
                'Nothing was ever paid on this subscription, so name its last day.', 'end_date_required'
            )
        if end < subscription.start_date:
            raise Refused('A subscription cannot end before it starts.', 'end_before_start')
        if paid_end is not None and end < paid_end:
            raise Refused(
                'That would cut off periods already paid for.', 'prepaid_periods', status.HTTP_409_CONFLICT
            )
        subscription.end_date = end
        subscription.save(update_fields=['end_date', 'updated_at'])
        return Response(self.get_serializer(subscription).data)

    @extend_schema(request=SubscriptionSkipPeriodSerializer, responses=SubscriptionSerializer)
    @action(
        detail=True, methods=['post'], url_path='skip-period',
        # Forgives a month's fee, so it is the coordinator's, like voiding a payment.
        permission_classes=(*permission_classes, IsTenantCoordinator),
    )
    @transaction.atomic
    def skip_period(self, request, pk=None):
        """
        "No vino ese mes": drop one owed, unpaid period, so it is neither owed
        nor covered. This subscription ends the day before it and a successor
        on the same plan, price and anchor opens on the next period, taking the
        payments made for the periods after it; skipping the first period just
        moves the start. Refused while the client has turns in that period they
        did not miss: dropping it would leave them charged one by one.

        Answers with the subscription that runs from the next period.
        """
        subscription = self._locked()
        body = SubscriptionSkipPeriodSerializer(data=request.data)
        body.is_valid(raise_exception=True)
        start = body.validated_data['period']
        k = billing.period_index(subscription, start)
        if k < 0 or billing.period_start(subscription, k) != start or start > billing.local_today(request.tenant):
            raise Refused('That is not a period owed on this plan.', 'not_an_owed_period')
        if subscription.cash_entries.filter(period=start, voided_at__isnull=True).exists():
            raise Refused('That period is paid; void the payment first.', 'period_paid', status.HTTP_409_CONFLICT)
        if billing.attended_in_period(subscription, k):
            raise Refused(
                'The client has turns in that period; charge it instead.', 'period_has_turns',
                status.HTTP_409_CONFLICT,
            )
        following = billing.period_start(subscription, k + 1)
        anchor = subscription.anchor_day or subscription.start_date.day
        if k == 0:
            subscription.start_date, subscription.anchor_day = following, anchor
            subscription.save(update_fields=['start_date', 'anchor_day', 'updated_at'])
            return Response(self.get_serializer(subscription).data)

        def split():
            subscription.end_date = start - timedelta(days=1)
            subscription.save(update_fields=['end_date', 'updated_at'])
            successor = Subscription.objects.create(
                tenant=request.tenant,
                client=subscription.client,
                plan=subscription.plan,
                price_override=subscription.price_override,
                start_date=following,
                anchor_day=anchor,
            )
            # Voided ones too, so each payment's history stays on one row.
            subscription.cash_entries.filter(period__gt=start).update(subscription=successor)
            return successor

        return Response(self.get_serializer(self._save_or_conflict(split)).data)

    @extend_schema(request=SubscriptionChangePlanSerializer, responses={201: SubscriptionSerializer})
    @action(detail=True, methods=['post'], url_path='change-plan')
    @transaction.atomic
    def change_plan(self, request, pk=None):
        """
        Move the client to another plan from their first UNPAID period.

        This subscription ends on the last day of the period running today, or
        of the last paid period if that is later, and a new one opens the day
        after with the same anchor. So every period up to now, and every one
        paid ahead, keeps the plan and the price it was paid at. A subscription
        that has not started and has nothing paid has no past to protect, so
        its plan is simply swapped.

        Answers with the subscription that now runs from that period.
        """
        subscription = self._locked()
        body = SubscriptionChangePlanSerializer(data=request.data, context={'request': request})
        body.is_valid(raise_exception=True)
        plan = body.validated_data['plan']
        override = body.validated_data.get('price_override')
        if override is not None:
            _admin_only(request, 'override the price', 'price_override_forbidden')
        today = billing.local_today(request.tenant)

        end = billing.last_paid_end(subscription)
        k = billing.period_index(subscription, today)
        if k >= 0:
            end = max(filter(None, (end, billing.period_end(subscription, k))))
        if end is None:
            subscription.plan, subscription.price_override = plan, override
            subscription.save(update_fields=['plan', 'price_override', 'updated_at'])
            return Response(self.get_serializer(subscription).data, status=status.HTTP_201_CREATED)

        def swap():
            subscription.end_date = end
            subscription.save(update_fields=['end_date', 'updated_at'])
            return Subscription.objects.create(
                tenant=request.tenant,
                client=subscription.client,
                plan=plan,
                price_override=override,
                start_date=end + timedelta(days=1),
                anchor_day=subscription.anchor_day or subscription.start_date.day,
            )

        successor = self._save_or_conflict(swap)
        return Response(self.get_serializer(successor).data, status=status.HTTP_201_CREATED)


class ReceivablesView(APIView):
    """
    Por cobrar: everyone who owes, oldest debt first, and whose current period
    falls due within three days. The front desk chases, so the coordinator
    reads it; staff do not, because it is the whole business's money. A client
    file still shows that one client's debt to anyone.
    """

    permission_classes = (IsAuthenticated, HasActiveMembership, HasCobros, IsTenantCoordinator)

    @extend_schema(responses=ReceivablesSerializer)
    def get(self, request):
        return Response(ReceivablesSerializer(billing.receivables(request.tenant)).data)


@extend_schema_view(
    list=extend_schema(
        parameters=[
            OpenApiParameter(
                'professional', int,
                description="Only this person's week. Omitted, the whole team's.",
            ),
        ],
    ),
)
class WorkScheduleViewSet(TenantScopedModelViewSet):
    """
    The recurring week: when each professional is normally at work.

    Readable by any active membership, because the agenda and the availability
    calculation both need it. Writable only by owner/admin: these rows decide
    what the public page offers to strangers, so widening them is a business
    decision, not a personal one.
    """

    queryset = WorkSchedule.objects.all()
    serializer_class = WorkScheduleSerializer
    # Bounded by staff times days of the week, and read whole to draw the week.
    pagination_class = None

    def get_permissions(self):
        permissions = super().get_permissions()
        if self.request.method not in SAFE_METHODS:
            permissions.append(IsTenantAdmin())
        return permissions

    def get_queryset(self):
        rows = super().get_queryset()
        professional = self.request.query_params.get('professional')
        if professional:
            rows = rows.filter(professional_id=professional)
        return rows

    @extend_schema(request=WeekSerializer, responses=WorkScheduleSerializer(many=True))
    @action(detail=False, methods=['put'])
    @transaction.atomic
    def week(self, request):
        """
        Replace one professional's whole week in one go: "Monday to Friday, 9
        to 6", or the same week as a colleague. All or nothing, so a request
        that fails halfway never leaves a week with three days copied.

        An empty `shifts` closes every day. Owner/admin, like every write here.
        """
        body = WeekSerializer(data=request.data, context=self.get_serializer_context())
        body.is_valid(raise_exception=True)
        professional = body.validated_data['professional']
        WorkSchedule.objects.for_tenant(request.tenant).filter(professional=professional).delete()
        rows = WorkSchedule.objects.bulk_create(
            WorkSchedule(tenant=request.tenant, professional=professional, **shift)
            for shift in body.validated_data['shifts']
        )
        rows.sort(key=lambda row: (row.weekday, row.start_time))
        return Response(WorkScheduleSerializer(rows, many=True).data)


@extend_schema_view(
    list=extend_schema(
        parameters=[
            OpenApiParameter('from', OpenApiTypes.DATE, description='YYYY-MM-DD, inclusive.'),
            OpenApiParameter('to', OpenApiTypes.DATE, description='YYYY-MM-DD, inclusive.'),
        ],
    ),
)
class TimeOffViewSet(TenantScopedModelViewSet):
    """
    Holidays, closures and absences: what comes out of the working week.

    Same split as the schedule, for the same reason -- except that a row here
    only ever REMOVES availability, which is why it is the one an owner reaches
    for in a hurry and why it stays cheap to write.
    """

    queryset = TimeOff.objects.all()
    serializer_class = TimeOffSerializer

    def get_permissions(self):
        permissions = super().get_permissions()
        if self.request.method not in SAFE_METHODS:
            permissions.append(IsTenantAdmin())
        return permissions

    def get_queryset(self):
        """
        Defaults to what is still ahead. A shop opening this list wants the
        closures it has to plan around, not every sick day since it opened --
        and past rows only grow.
        """
        rows = super().get_queryset()
        tz = ZoneInfo(self.request.tenant.timezone)
        since = self._parse_day(self.request.query_params.get('from'), tz, 'from')
        until = self._parse_day(self.request.query_params.get('to'), tz, 'to')

        if since is None and until is None:
            return rows.filter(end__gte=timezone.now())
        if since is not None:
            rows = rows.filter(end__gt=since)
        if until is not None:
            rows = rows.filter(start__lt=until + timedelta(days=1))
        return rows

    @staticmethod
    def _parse_day(value, tz, field):
        if value is None:
            return None
        try:
            return datetime.strptime(value, '%Y-%m-%d').replace(tzinfo=tz)
        except ValueError:
            raise ValidationError({field: 'Use YYYY-MM-DD.'})


class ProfessionalViewSet(mixins.ListModelMixin, viewsets.GenericViewSet):
    """
    The people this tenant's agenda can book, so a client can label and colour a
    slot without asking who each `professional` id belongs to.

    Not a TenantScopedModelViewSet: that base re-scopes through TenantOwnedMixin's
    `for_tenant`, and Membership has no such manager -- it IS the tenant link.
    The scoping is therefore written out here.

    List only. There is no detail route because nothing needs one: the agenda
    reads the whole list once to resolve ids, and memberships are created by
    invitation, never here.

    Unpaginated on purpose. This is a reference list read to resolve ids, so a
    truncated first page would silently mislabel every slot belonging to the
    professionals on page two. It is bounded by a business's staff, not by data.
    """

    serializer_class = ProfessionalSerializer
    permission_classes = (IsAuthenticated, HasActiveMembership)
    pagination_class = None

    def get_queryset(self):
        return (
            Membership.professionals_for(self.request.tenant)
            .select_related('user')
            .order_by('user__first_name', 'user__email')
        )


class AgendaPagination(PageNumberPagination):
    """
    Lets the agenda ask for its whole week in one response.

    The project default of 50 turns a busy shop's week into five sequential
    round trips -- five times the JWT check, the tenant lookup and the throttle
    hit -- to draw one screen. But the backlog and the request queue deliberately
    read only page one, so raising the default for everybody would hand them a
    payload five times larger for no gain. Hence a parameter rather than a new
    default: the grid asks, nothing else has to.

    `max_page_size` is the actual guard. The agenda's range is bounded by the
    calendar, so a big page is safe there; the cap is what stops the parameter
    being a way to ask for an unbounded scan.
    """

    page_size_query_param = 'page_size'
    max_page_size = 300


@extend_schema_view(
    list=extend_schema(
        parameters=[
            OpenApiParameter(
                'from',
                OpenApiTypes.DATE,
                description='First calendar day to include (YYYY-MM-DD), read in the '
                            'tenant timezone. Inclusive.',
            ),
            OpenApiParameter(
                'to',
                OpenApiTypes.DATE,
                description='Last calendar day to include (YYYY-MM-DD), read in the '
                            'tenant timezone. Inclusive of the whole day.',
            ),
            OpenApiParameter(
                'professional',
                OpenApiTypes.INT,
                description='Membership id of the professional attending.',
            ),
            OpenApiParameter(
                 'status',
                OpenApiTypes.STR,
                enum=Appointment.Status.values,
                description='Only appointments in this status.',
            ),
        ],
    ),
)
class AppointmentViewSet(NoHeuristicCacheMixin, TenantScopedModelViewSet):
    """
    The agenda: booking slots, moving them, and closing them out.

    A docstring of its own is not decoration. drf-spectacular describes an
    endpoint with `inspect.getdoc(view)`, which walks the MRO -- so without one
    here the public API documentation showed whatever the first base class
    happened to say about its own internals. That is how a note about
    Cache-Control ended up describing "list appointments".
    """

    permission_classes = (IsAuthenticated, HasActiveMembership, OwnsAppointmentOrActsForTheTeam)
    pagination_class = AgendaPagination
    queryset = (
        Appointment.objects
        # `created_by__user` is not optional here, it is an N+1 fix. The
        # serializer reads `created_by.display_name`, which walks TWO relations,
        # so without this every row costs two extra queries: 50 rows went from 5
        # queries to 105. It hid behind the seed data, where `created_by` is
        # null and DRF short-circuits to the field default -- every appointment
        # booked through the API has it set, so only real use showed it.
        .select_related(*TURN_RELATIONS)
        # The links, not the clients: the serializer reads attendance off the
        # through row, and prefetching only `clients` would query it per slot.
        # `cash_entries` is what each attendee's billing reads to know whether
        # they paid (billing.attendee_billing). The plans, payments and quota
        # turns behind the rest of it come from get_queryset, once per page
        # instead of per row.
        .prefetch_related(*ROSTER_PREFETCHES)
    )
    serializer_class = AppointmentSerializer

    def get_serializer(self, *args, **kwargs):
        # The list renders its page by hand (serializers.appointment_row): same
        # bytes, a fraction of the time. Everything else, the schema included,
        # still goes through AppointmentSerializer.
        if self.action == 'list' and kwargs.get('many'):
            return SimpleNamespace(data=[appointment_row(one) for one in args[0]])
        return super().get_serializer(*args, **kwargs)

    # The widest range `summary` will aggregate. A screen asks for a week, or a
    # month at the outside; past a year the request stops being a view of the
    # diary and becomes a walk of the whole table.
    MAX_SUMMARY_DAYS = 366

    def get_queryset(self):
        """
        The agenda, filtered. `from`/`to` are calendar days (YYYY-MM-DD) read in
        the tenant timezone, not UTC (R13): a 23:00 local appointment stored as
        the next UTC day still belongs to its local day. Both ends inclusive.
        """
        queryset = super().get_queryset()
        params = self.request.query_params
        tz = ZoneInfo(self.request.tenant.timezone)

        professional = params.get('professional')
        if professional is not None:
            if not professional.isdigit():
                raise ValidationError({'professional': 'Must be a membership id.'})
            queryset = queryset.filter(professional_id=professional)

        status = params.get('status')
        if status is not None:
            if status not in Appointment.Status.values:
                raise ValidationError({'status': f'Must be one of {Appointment.Status.values}.'})
            queryset = queryset.filter(status=status)

        day_from = self._parse_day(params.get('from'), tz, 'from')
        if day_from is not None:
            queryset = queryset.filter(start__gte=day_from)

        day_to = self._parse_day(params.get('to'), tz, 'to')
        if day_to is not None:
            # Inclusive of the whole 'to' day: up to the next local midnight.
            queryset = queryset.filter(start__lt=day_to + timedelta(days=1))

        # A bounded range (the agenda's period, the month's backlog) reads each
        # attendee's turns near it, for the quota, instead of their whole
        # history; anything else (a single turn, the queue) keeps the history.
        near = (day_from, day_to + timedelta(days=1)) if day_from and day_to else None
        queryset = queryset.prefetch_related(*billing.client_prefetches('client_links__client__', near=near))

        return queryset

    @extend_schema(
        parameters=[
            OpenApiParameter(
                'from',
                OpenApiTypes.DATE,
                required=True,
                description='First local day to include (YYYY-MM-DD). Inclusive.',
            ),
            OpenApiParameter(
                'to',
                OpenApiTypes.DATE,
                required=True,
                description='Last local day to include (YYYY-MM-DD). Inclusive.',
            ),
        ],
        responses=DayLoadSerializer(many=True),
    )
    # `pagination_class=None` is not decoration: the router's paginator applies
    # to every list-shaped route on the viewset, so drf-spectacular described
    # this one as a paged envelope -- count/next/previous/results -- while the
    # handler below returns a bare list. The generated client believed the
    # schema. Seven rows never need a second page anyway.
    @action(detail=False, methods=['get'], pagination_class=None)
    def summary(self, request):
        """
        How full each day of the range is: one row per day instead of every slot
        on it.

        Why it exists. The agenda's week strip needs fourteen integers -- a count
        and a busy-minutes figure for each of seven days -- and the only way to
        get them was to page through the whole week on the list endpoint. For a
        shop with a couple of hundred bookings a week that is five requests every
        thirty seconds, each carrying full slots with their service, professional
        and roster attached, so the client can add them up and throw the rows
        away. This is one query over two columns.

        Days with nothing on them are absent rather than sent as zeros: the
        caller is drawing a fixed row of days and already knows which ones it
        asked for, so a day missing here means the same thing a zero would, in
        fewer bytes.

        Cancelled slots are out -- they held nothing. Pending ones are IN: a
        request nobody has answered still holds its hour, which is exactly what
        the overlap constraint says about it.
        """
        params = request.query_params
        if not params.get('from') or not params.get('to'):
            raise ValidationError('Both `from` and `to` are required.')

        tz = ZoneInfo(request.tenant.timezone)
        day_from = self._parse_day(params['from'], tz, 'from')
        day_to = self._parse_day(params['to'], tz, 'to')
        if day_to < day_from:
            raise ValidationError({'to': 'Cannot be before `from`.'})
        # A screen shows a week, a month at the very most. Anything past a year
        # is a scrape, and it would walk every appointment the tenant has.
        if (day_to - day_from).days > self.MAX_SUMMARY_DAYS:
            raise ValidationError(
                {'to': f'Ask for at most {self.MAX_SUMMARY_DAYS} days at a time.'}
            )

        spans = (
            self.get_queryset()
            .exclude(status=Appointment.Status.CANCELLED)
            # Two columns and no model instances. The class queryset carries a
            # select_related and a prefetch for the serializer's benefit, and
            # this endpoint reads neither a service, nor a professional, nor a
            # roster -- values_list leaves all three unpaid for.
            .values_list('start', 'end')
        )
        return Response(DayLoadSerializer(daily_load(spans, tz), many=True).data)

    # AppointmentSerializer.validate() checks for a clash and cannot hold what it
    # found free: between its .exists() and the INSERT, another transaction can
    # book the same range. no_overlap_per_professional (appointment.py) is what
    # actually stops the double booking, and uncaught it reached the handler as
    # an IntegrityError -- a 500 telling two receptionists working at once that
    # the server broke, when the correct answer is "somebody beat you to it".
    #
    # Both hooks, and only these two: cancel() takes a row OUT of the constraint's
    # condition and complete() leaves its range untouched, so neither can raise it.
    def perform_create(self, serializer):
        # Who booked it, recorded here and never taken from the payload. The
        # public page leaves this null and says so through `source`, so the two
        # ways a slot can enter the diary stay told apart.
        self._save_or_conflict(
            lambda s: s.save(tenant=self.request.tenant, created_by=self.request.membership),
            serializer,
        )
        serializer.instance.client_links.update(added_by=self.request.membership)
        notify.notify(notify.BOOKED, appointment=serializer.instance, actor=self.request.membership)

    def perform_update(self, serializer):
        # Once anybody is marked, the turn is the record of what happened:
        # moving it or changing its service or roster would rewrite that record.
        # Withdrawing every mark opens it again.
        appointment = serializer.instance
        self._refuse_if_marked(appointment)
        was_with, was_at = appointment.professional, appointment.start
        was_clients = list(appointment.clients.all())
        self._save_or_conflict(super().perform_update, serializer)
        appointment.client_links.exclude(client__in=was_clients).update(added_by=self.request.membership)
        notify.edited(
            appointment, actor=self.request.membership, was_with=was_with, was_at=was_at, was_clients=was_clients,
        )

    def perform_destroy(self, instance):
        # Filed first: the FK is SET_NULL, so the row survives the slot it names.
        with transaction.atomic():
            notify.notify(notify.CANCELLED, appointment=instance, actor=self.request.membership)
            super().perform_destroy(instance)

    def _refuse_if_marked(self, appointment):
        if self._has_marks(appointment):
            raise Refused(
                'Attendance is already marked on this appointment.',
                'attendance_marked',
                status.HTTP_409_CONFLICT,
            )

    @staticmethod
    def _has_marks(appointment):
        return appointment.client_links.exclude(
            attendance=AppointmentClient.Attendance.PENDING
        ).exists()

    @staticmethod
    def _save_or_conflict(save, serializer):
        try:
            # atomic() and not a bare try: a failed statement marks the whole
            # surrounding transaction for rollback, so catching the error and
            # carrying on is only safe from inside a savepoint of its own. It
            # costs nothing today (no ATOMIC_REQUESTS, so this IS the
            # transaction) and is what keeps this correct if that ever changes
            # or a caller wraps a batch of bookings -- which §2.4's recurring
            # series will.
            with transaction.atomic():
                save(serializer)
        except IntegrityError as exc:
            # By constraint name: any other integrity failure here is a real
            # fault and has to keep surfacing as one instead of being dressed up
            # as an ordinary scheduling clash.
            if 'no_overlap_per_professional' not in str(exc):
                raise
            raise Overlaps() from exc

    @staticmethod
    def _parse_day(value, tz, field):
        if value is None:
            return None
        try:
            return datetime.strptime(value, '%Y-%m-%d').replace(tzinfo=tz)
        except ValueError:
            raise ValidationError({field: 'Use YYYY-MM-DD.'})

    def _transition(self, appointment, apply):
        try:
            apply()
        except DjangoValidationError as exc:
            raise ValidationError(exc.messages)
        return Response(self.get_serializer(appointment).data)

    @extend_schema(request=AppointmentCancelSerializer, responses=AppointmentSerializer)
    @action(detail=True, methods=['post'])
    def cancel(self, request, pk=None):
        """
        Call this turn off for `clients`, or for everybody in it when none are
        named. The others keep the turn: a turn is cancelled only once nobody is
        left in it.

        In a series `scope` reaches further: `weekday` is this turn and the later
        ones on the same weekday ("todos los miércoles"), `following` every later
        one. Each client leaves only the turns of their own enrolment, and a later
        turn already cancelled, completed or with attendance marked is left as it
        is. Answers this turn as it now stands.
        """
        appointment = self.get_object()
        body = AppointmentCancelSerializer(data=request.data, context={'request': request})
        body.is_valid(raise_exception=True)
        reason = body.validated_data.get('reason', '')
        scope = body.validated_data.get('scope', 'this')
        links = {link.client_id: link for link in appointment.client_links.all()}
        named = body.validated_data.get('clients')
        if named and any(client.pk not in links for client in named):
            raise ValidationError({'clients': 'That client is not on this turn.'})
        leaving = [links[client.pk] for client in named] if named else list(links.values())

        if scope == 'this':
            # Somebody already came, or failed to: the turn happened, so nobody
            # can be called off it. Withdrawing every mark opens it again.
            self._refuse_if_marked(appointment)
            if len(leaving) == len(links):
                return self._cancel_turn(appointment, reason)
            runs, turns = {appointment.pk: {link.client_id for link in leaving}}, [appointment]
        else:
            self._require_series(appointment)
            runs = self._enrolments(appointment, leaving)
            turns = self._later(appointment).filter(pk__in=runs).select_for_update(of=('self',))

        zone = ZoneInfo(request.tenant.timezone)
        weekday = appointment.start.astimezone(zone).weekday()
        cancelled, left = [], []
        with transaction.atomic():
            for one in turns:
                if scope == 'weekday' and one.start.astimezone(zone).weekday() != weekday:
                    continue
                # A marked occurrence already happened; it stays, like a completed one.
                if self._has_marks(one):
                    continue
                going = runs[one.pk]
                if {link.client_id for link in one.client_links.all()} <= going:
                    one.cancel(reason)
                    cancelled.append(one.pk)
                else:
                    one.client_links.filter(client_id__in=going).delete()
                    one.save(update_fields=['updated_at'])
                    left.append(one.pk)

            # ONE notice per kind for the whole run, not one per occurrence:
            # forty rows saying the same thing is a bell nobody opens again.
            fresh = {one.pk: one for one in self.get_queryset().filter(pk__in=cancelled + left)}
            if cancelled:
                notify.notify(notify.CANCELLED, appointment=fresh[cancelled[0]], actor=request.membership)
            if left:
                notify.notify(
                    notify.CHANGED, appointment=fresh[left[0]], actor=request.membership,
                    detail=notify.roster_detail([link.client for link in leaving], []),
                )

        return Response(self.get_serializer(self.get_queryset().get(pk=appointment.pk)).data)

    def _cancel_turn(self, appointment, reason):
        # Cancelling a request that is still waiting is the shop saying no:
        # news to the client who asked, not only to the professional.
        turning_down = appointment.status == Appointment.Status.PENDING
        with transaction.atomic():
            response = self._transition(appointment, lambda: appointment.cancel(reason))
            notify.notify(
                notify.REJECTED if turning_down else notify.CANCELLED,
                appointment=appointment, actor=self.request.membership,
            )
        return response

    @staticmethod
    def _enrolments(appointment, leaving):
        """
        {turn id: the leaving clients enrolled in it}, over each client's own
        term: a client who joined somebody else's class leaves that class, not
        the series it was created by. Rows from before the enrolment was
        recorded only carry the appointment's series.
        """
        runs = defaultdict(set)
        for link in leaving:
            term = link.series_id or appointment.series_id
            enrolled = AppointmentClient.objects.filter(client_id=link.client_id).filter(
                Q(series_id=term) | Q(series__isnull=True, appointment__series_id=term)
            )
            for turn in enrolled.values_list('appointment_id', flat=True):
                runs[turn].add(link.client_id)
        return runs

    @extend_schema(request=JoinSerializer, responses=AppointmentSerializer)
    @action(detail=True, methods=['post'])
    def join(self, request, pk=None):
        """
        Move some of this turn's clients into `into`, another turn of the same
        professional: what a reschedule onto an hour that is already taken
        becomes, since two turns can never share it. All or nothing.

        A client who already paid this turn goes with the payment, re-linked to
        `into`: the same service is the same price, so nothing is owed or paid
        twice, and the money's amount, caja and day do not change. Across two
        services the price differs, so that client is refused. A turn left
        empty is cancelled with `reason`, never deleted, so the client's
        history still says it was moved.

        Answers `into` as it now stands.
        """
        source = self.get_object()
        body = JoinSerializer(data=request.data, context={'request': request})
        body.is_valid(raise_exception=True)
        into_pk = body.validated_data['into'].pk
        clients = body.validated_data['clients']
        if into_pk == source.pk:
            raise Refused('A turn cannot be joined into itself.', 'join_same')

        with transaction.atomic():
            # Both rows locked, in a fixed order so two joins crossing the same
            # pair cannot deadlock: the rosters and payments below are read and
            # written with nobody else changing them.
            locked = {
                one.pk: one
                for one in Appointment.objects.select_for_update().filter(pk__in=(source.pk, into_pk)).order_by('pk')
            }
            source, into = locked[source.pk], locked[into_pk]
            self.check_object_permissions(request, into)
            self._refuse_join(source, into, clients)

            moved = [client.pk for client in clients]
            # Off the series too: the rule that put them on this slot did not
            # put them on that one.
            source.client_links.filter(client__in=moved).update(
                appointment=into, series=None, added_by=request.membership,
            )
            CashEntry.objects.filter(
                appointment=source, client__in=moved, voided_at__isnull=True,
            ).update(appointment=into)
            if not source.client_links.exists():
                source.cancel(body.validated_data.get('reason', ''))
            # One notice for one gesture, about the turn the clients are in now.
            notify.notify(
                notify.CHANGED, appointment=into, actor=request.membership,
                detail=notify.roster_detail([], clients),
            )

        return Response(self.get_serializer(self.get_queryset().get(pk=into.pk)).data)

    def _refuse_join(self, source, into, clients):
        if into.professional_id != source.professional_id:
            raise Refused('Both turns must be with the same professional.', 'join_other_professional')
        scheduled = Appointment.Status.SCHEDULED
        if source.status != scheduled or into.status != scheduled:
            raise Refused('Only two scheduled turns can be joined.', 'join_not_scheduled', status.HTTP_409_CONFLICT)
        self._refuse_if_marked(source)
        self._refuse_if_marked(into)

        here = set(source.client_links.values_list('client_id', flat=True))
        there = set(into.client_links.values_list('client_id', flat=True))
        moved = {client.pk for client in clients}
        if not moved <= here:
            raise Refused('Every client must be in this turn.', 'join_not_in_turn')
        if moved & there:
            raise Refused('A client is already in that turn.', 'join_already_there', status.HTTP_409_CONFLICT)
        if len(there) + len(moved) > into.capacity:
            raise Refused('That turn has no room for them.', 'join_full', status.HTTP_409_CONFLICT)
        paid = CashEntry.objects.filter(appointment=source, client__in=moved, voided_at__isnull=True)
        if source.service_id != into.service_id and paid.exists():
            raise Refused(
                'A client paid this turn, and that one is another service.',
                'join_paid_other_service',
                status.HTTP_409_CONFLICT,
            )

    # No body: the URL already names the transition.
    @extend_schema(request=None, responses=AppointmentSerializer)
    @action(detail=True, methods=['post'])
    def complete(self, request, pk=None):
        appointment = self.get_object()
        return self._transition(appointment, appointment.complete)

    # No body: the URL already names the transition.
    @extend_schema(request=None, responses=AppointmentSerializer)
    @action(detail=True, methods=['post'])
    def confirm(self, request, pk=None):
        """
        The shop accepting a request that came off the public page.

        Turning one down has no action of its own: that is `cancel`, which is
        already the transition that gives a slot back and already carries the
        reason the shop typed.
        """
        appointment = self.get_object()
        # A request for an hour that has gone by can only be turned down: the
        # client was never told yes, and saying it now is for a turn that is over.
        # The sweep expires these within a tick (send_reminders._run_requests).
        if appointment.status == Appointment.Status.PENDING and appointment.start <= timezone.now():
            raise Refused('This request is for a time that has already passed.', 'request_expired')
        with transaction.atomic():
            response = self._transition(appointment, appointment.confirm)
            notify.notify(notify.ACCEPTED, appointment=appointment, actor=request.membership)
        return response

    # No body, and idempotent: a colleague who told the client first is not an
    # error, only one less thing owed.
    @extend_schema(request=None, responses=AppointmentSerializer)
    @action(detail=True, methods=['post'], url_path='answer-told')
    def answer_told(self, request, pk=None):
        """
        The client has been told the shop's answer to their request: the person
        who answered tapped "Enviar por WhatsApp" in the turno sheet. wa.me
        cannot report whether the message actually went, so the tap is the fact.
        """
        appointment = self.get_object()
        appointment.answer_told()
        return Response(self.get_serializer(appointment).data)

    @property
    def billing_exempt(self):
        # Telling a client the answer is a conversation, not the business's
        # work: a late Kyo payment must never leave somebody without a reply.
        return self.action == 'answer_told'

    def _following(self, appointment):
        """
        This occurrence and every later one in the same arrangement.

        From `start` and not from the id: an occurrence moved to another day is
        still where it now sits, and "the following ones" means the ones that
        come after it in time. Cancelled ones are already out of the way, and a
        completed one is history nothing may rewrite.
        """
        return self._later(appointment).filter(series_id=appointment.series_id)

    def _later(self, appointment):
        """This turn and every later scheduled one, loaded for serialising."""
        return (
            Appointment.objects.for_tenant(self.request.tenant)
            .filter(start__gte=appointment.start, status=Appointment.Status.SCHEDULED)
            # The same related loading the class queryset carries, and for the
            # same reason: both actions below answer with AppointmentSerializer,
            # which reads the professional, whoever booked it and the roster. On
            # `service` alone a forty-week arrangement cost four queries per
            # occurrence to serialise the answer.
            .select_related(*TURN_RELATIONS)
            .prefetch_related(*ROSTER_PREFETCHES, *billing.client_prefetches('client_links__client__'))
            .order_by('start')
        )

    @staticmethod
    def _require_series(appointment):
        if appointment.series_id is None:
            raise ValidationError('This appointment is not part of a series.')

    @extend_schema(
        request=RescheduleFollowingSerializer,
        responses=MovedFollowingSerializer,
    )
    @action(detail=True, methods=['post'], url_path='reschedule-following')
    def reschedule_following(self, request, pk=None):
        """
        Move this occurrence and the rest to a new time of day, keeping each on
        its own date. Optionally hand them to another professional.

        A clash leaves that one occurrence where it was rather than failing the
        move: the class changed hour, and the one week the room was already
        taken is a thing the receptionist has to see, not a reason to abandon
        the other thirty-nine. Which ones stayed behind is in `skipped`.

        In a series with a time per day only this weekday moves.
        """
        appointment = self.get_object()
        self._require_series(appointment)

        body = RescheduleFollowingSerializer(data=request.data, context={'request': request})
        body.is_valid(raise_exception=True)
        professional = body.validated_data.get('professional')
        if professional is not None and professional != request.membership:
            if not request.membership.can_schedule_for_others():
                raise ValidationError(
                    'Your role only allows booking appointments for yourself.'
                )

        zone = ZoneInfo(request.tenant.timezone)
        new_time = body.validated_data['time']
        moved, skipped = [], []

        # The occurrence acted on is refused outright when the new hour is
        # closed; a later one on a holiday stays where it was, like a clash.
        new_start = datetime.combine(appointment.start.astimezone(zone).date(), new_time).replace(tzinfo=zone)
        refuse_if_closed(
            request.tenant, professional or appointment.professional,
            new_start, new_start + appointment.service.duration, field='time',
        )
        following = list(self._following(appointment))
        # A series with a time per day keeps each day's hour: moving Monday's
        # class says nothing about Wednesday's. One time for every day still
        # moves the whole run, as it always did.
        if appointment.series.times:
            weekday = appointment.start.astimezone(zone).weekday()
            following = [one for one in following if one.start.astimezone(zone).weekday() == weekday]
        checks = {}

        def closed(one):
            # Per professional: occurrences of one run can have been handed out.
            if one.professional_id not in checks:
                checks[one.professional_id] = opening_check(
                    request.tenant, one.professional, new_start, following[-1].end + timedelta(days=1),
                )
            return checks[one.professional_id](one.start, one.end)

        for one in following:
            was_at = one.start
            local_day = was_at.astimezone(zone).date()
            # Left where it was, like a clash: a turn with attendance marked
            # already happened where it says it did.
            if self._has_marks(one):
                skipped.append(local_day)
                continue
            # Rebuilt from the local date plus the new wall-clock time, the same
            # way the series was generated: adding an offset to a UTC instant
            # would move an occurrence on the far side of a DST boundary to the
            # wrong hour.
            one.start = datetime.combine(local_day, new_time).replace(tzinfo=zone)
            one.end = one.start + one.service.duration
            if professional is not None:
                one.professional = professional
            if closed(one):
                skipped.append(local_day)
                continue
            # Handing the series to someone else without changing the hour moves
            # nobody's day, so it leaves the badge off.
            if one.start != was_at:
                one.rescheduled_from = was_at
                # Same reason as the single-appointment path, and this is where
                # it bites hardest: one POST moves an entire run, so a term of
                # Mondays could go silent all at once, on exactly the imminent
                # occurrences where a wrong reminder costs the most.
                one.reminder_sent_at = None
            try:
                with transaction.atomic():
                    one.save(update_fields=[
                        'start', 'end', 'professional', 'rescheduled_from',
                        'reminder_sent_at', 'updated_at',
                    ])
            except IntegrityError as exc:
                if 'no_overlap_per_professional' not in str(exc):
                    raise
                skipped.append(local_day)
                continue
            moved.append(one)

        # One row for the run, like a cancel with a scope.
        if moved:
            notify.edited(
                moved[0], actor=request.membership,
                was_with=appointment.professional, was_at=appointment.start,
            )

        return Response({
            'appointments': self.get_serializer(moved, many=True).data,
            'skipped': [day.isoformat() for day in skipped],
        })

    @extend_schema(request=RosterFollowingSerializer, responses=MovedFollowingSerializer)
    @action(detail=True, methods=['post'], url_path='roster-following')
    def roster_following(self, request, pk=None):
        """
        Add clients to, or take them off, this occurrence and the rest of the
        arrangement: a client who joins the Monday class joins the term.

        Per occurrence, a change that does not fit is left out and its day
        answered in `skipped`: the class is full, somebody was already marked,
        the client already paid it, or taking them off would leave it empty
        (that is cancelling, which has its own button). Already in, or already
        out, is not a refusal: there is nothing to do.
        """
        appointment = self.get_object()
        self._require_series(appointment)
        body = RosterFollowingSerializer(data=request.data, context={'request': request})
        body.is_valid(raise_exception=True)
        add = body.validated_data.get('add', [])
        remove = {client.pk for client in body.validated_data.get('remove', [])}
        tz = ZoneInfo(request.tenant.timezone)

        scope = body.validated_data.get('scope', 'following')
        weekday = appointment.start.astimezone(tz).weekday()

        changed, skipped = [], []
        with transaction.atomic():
            for one in self._following(appointment).select_for_update(of=('self',)):
                if scope == 'this' and one.pk != appointment.pk:
                    continue
                if scope == 'weekday' and one.start.astimezone(tz).weekday() != weekday:
                    continue
                here = {link.client_id for link in one.client_links.all()}
                joining = [client for client in add if client.pk not in here]
                leaving = remove & here
                if not joining and not leaving:
                    continue
                paid = {entry.client_id for entry in one.cash_entries.all() if entry.voided_at is None}
                if (
                    self._has_marks(one)
                    or len(here) - len(leaving) + len(joining) > one.capacity
                    or not here - leaving | {client.pk for client in joining}
                    or leaving & paid
                ):
                    skipped.append(one.start.astimezone(tz).date())
                    continue
                one.client_links.filter(client__in=leaving).delete()
                AppointmentClient.objects.bulk_create([
                    AppointmentClient(
                        appointment=one, client=client, series_id=one.series_id, added_by=request.membership,
                    )
                    for client in joining
                ])
                one.save(update_fields=['updated_at'])
                changed.append(one.pk)

            # One notice for the run, like the other series actions.
            if changed:
                notify.notify(
                    notify.CHANGED, appointment=appointment, actor=request.membership,
                    detail=notify.roster_detail(
                        [client for client in body.validated_data.get('remove', [])], add,
                    ),
                )

        fresh = self.get_queryset().filter(pk__in=changed).order_by('start')
        return Response({
            'appointments': self.get_serializer(fresh, many=True).data,
            'skipped': [day.isoformat() for day in skipped],
        })

    @extend_schema(request=ChargeTurnSerializer, responses={201: CashEntrySerializer})
    # Taking money for a turn is Cobros. The tuple is the class's own plus the
    # add-on: an action's permission_classes replaces the class's, it does not
    # extend it.
    @action(detail=True, methods=['post'], permission_classes=(*permission_classes, HasCobros))
    def charge(self, request, pk=None):
        """
        Take payment from ONE attendee for this turn: a cash entry linked to the
        turn and the client, at the amount the billing state says unless the
        counter typed another.

        Refused for an attendee who is covered by a plan or has already paid --
        the two states with nothing to charge -- and for a turn that is
        cancelled or still a pending request, which nobody owes anything for.

        Through get_object(), so the appointment rule applies: staff charge
        their own turns, the team roles anyone's. A colleague's client at the
        till is charged from the client file (charge-all) or by the front desk.
        """
        appointment = self.get_object()
        if appointment.status in (Appointment.Status.CANCELLED, Appointment.Status.PENDING):
            raise Refused(
                'Only a booked turn can be charged.', 'turn_not_chargeable', status.HTTP_409_CONFLICT
            )
        body = ChargeTurnSerializer(data=request.data)
        body.is_valid(raise_exception=True)

        link = next(
            (one for one in appointment.client_links.all() if one.client_id == body.validated_data['client']),
            None,
        )
        if link is None:
            raise Refused('That client is not in this appointment.', 'not_an_attendee')

        state = billing.attendee_billing(link)
        if state['state'] == billing.State.PAID:
            raise AlreadyPaid()
        if state['state'] in (billing.State.PLAN_OWED, billing.State.NO_SHOW):
            # plan_owed's amount is the plan's debt, not this turn's: judge the
            # turn on itself, so a covered one is settled by paying the month.
            # A no-show owes nothing, but a shop that bills absences charges it
            # on purpose, at the turn's own price.
            state = billing._turn_state(link)
        if state['state'] == billing.State.COVERED:
            raise Refused('Nothing to charge: this turn is covered by the plan.', 'covered_by_plan')
        # charge and extra carry the turn's price; no_price has none.
        default = state.get('amount')
        amount = body.validated_data.get('amount', default)
        if default is not None and amount != default:
            _admin_only(request, 'edit the amount', 'amount_edit_forbidden')
        if amount is None:
            raise Refused('This turn has no price, so say how much was paid.', 'amount_required')

        (entry,) = _file_payments([
            _turn_payment(request, link.client, appointment, amount, body.validated_data)
        ], body.validated_data.get('caja'))
        return Response(CashEntrySerializer(entry).data, status=status.HTTP_201_CREATED)

    @extend_schema(request=AttendanceSerializer, responses=AppointmentSerializer)
    @action(detail=True, methods=['post'])
    def attendance(self, request, pk=None):
        """
        Record whether ONE person in the slot turned up. Deliberately not a
        transition on the appointment: a booking for four has four answers, and
        the booking's own status has nothing to say about any of them.
        """
        appointment = self.get_object()
        body = AttendanceSerializer(data=request.data)
        body.is_valid(raise_exception=True)

        # .filter on the related manager, not the prefetched cache, so an id that
        # belongs to another appointment cannot be silently accepted.
        link = appointment.client_links.filter(client_id=body.validated_data['client']).first()
        if link is None:
            raise ValidationError({'client': 'That client is not in this appointment.'})

        try:
            link.mark(body.validated_data['attendance'])
        except DjangoValidationError as exc:
            raise ValidationError(exc.messages)

        # Re-read: the instance fetched above carries a prefetched client_links
        # cache still holding the value that was just replaced.
        return Response(self.get_serializer(self.get_object()).data)
