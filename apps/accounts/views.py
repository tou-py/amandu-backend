from django.utils import timezone
from drf_spectacular.utils import OpenApiResponse, extend_schema, inline_serializer
from rest_framework import mixins, serializers, status, viewsets
from rest_framework.decorators import action
from rest_framework.permissions import AllowAny, IsAuthenticated
from rest_framework.response import Response
from rest_framework.throttling import ScopedRateThrottle
from rest_framework.views import APIView
from rest_framework_simplejwt.views import TokenObtainPairView

from apps.accounts import signup
from apps.accounts.emails import (
    send_already_registered_email,
    send_invitation_email,
    send_password_reset_email,
    send_verification_email,
)
from apps.accounts.models import CustomUser, Invitation, Membership, Notification, PushSubscription
from apps.accounts.serializers import (
    AcceptInvitationSerializer,
    ActiveMembershipSerializer,
    ChangePasswordSerializer,
    EmailSerializer,
    InvitationSerializer,
    MeSerializer,
    MemberPhotoSerializer,
    MemberSerializer,
    NotificationSerializer,
    PasswordResetConfirmSerializer,
    PushDeviceSerializer,
    PushSeenSerializer,
    PushSubscriptionSerializer,
    PushTestResultSerializer,
    SessionSerializer,
    SignupSerializer,
    TenantAwareTokenObtainPairSerializer,
    TokenSerializer,
    session_for,
)
from apps.commons.errors import Refused
from apps.commons.mixins import NoHeuristicCacheMixin
from apps.tenancy.permissions import HasActiveMembership, IsTenantAdmin
from apps.tenancy.viewsets import TenantScopedModelViewSet


@extend_schema(
    responses=inline_serializer(
        name='Login',
        fields={
            'access': serializers.CharField(),
            'refresh': serializers.CharField(),
            'memberships': ActiveMembershipSerializer(many=True),
        },
    )
)
class LoginView(TokenObtainPairView):
    """Email/password login that also returns the user's active memberships."""

    serializer_class = TenantAwareTokenObtainPairSerializer
    # Tighter than the global anon rate: this is the endpoint a credential
    # brute-force hammers. Overrides DEFAULT_THROTTLE_CLASSES for this view.
    throttle_classes = (ScopedRateThrottle,)
    throttle_scope = 'login'


class MeView(APIView):
    """
    Identity plus the tenants the caller may act for, callable any time in the
    session. This is what lets a multi-tenant client render (and refresh) its
    tenant switcher without logging in again -- the membership list otherwise
    only arrives at login and is lost on a token refresh or a page reload.

    Switching needs no endpoint of its own: the client just sends a different
    X-Tenant-ID on the next request, and HasActiveMembership re-validates it.
    Requires only authentication, never an active tenant -- picking one is the
    whole point.

    PATCH edits the caller's own profile, and only ever theirs: the serializer is
    bound to request.user, so there is no id in the payload to point elsewhere.
    """

    permission_classes = (IsAuthenticated,)

    @extend_schema(responses=MeSerializer)
    def get(self, request):
        return Response(MeSerializer(request.user).data)

    @extend_schema(request=MeSerializer, responses=MeSerializer)
    def patch(self, request):
        serializer = MeSerializer(request.user, data=request.data, partial=True)
        serializer.is_valid(raise_exception=True)
        serializer.save()
        return Response(serializer.data)


class AcceptTermsView(APIView):
    """The caller accepts the current terms and privacy policy, and that record is the evidence."""

    permission_classes = (IsAuthenticated,)

    @extend_schema(request=None, responses={204: OpenApiResponse(description='Recorded; no body.')})
    def post(self, request):
        request.user.accept_terms()
        return Response(status=status.HTTP_204_NO_CONTENT)


class ChangePasswordView(APIView):
    """
    Separate from the profile PATCH on purpose: this one needs the current
    password as proof, returns no body, and is the endpoint worth throttling.
    Folding it into the profile would put a credential check on every name edit.
    """

    permission_classes = (IsAuthenticated,)
    throttle_classes = (ScopedRateThrottle,)
    throttle_scope = 'change-password'

    @extend_schema(
        request=ChangePasswordSerializer,
        responses={204: OpenApiResponse(description='Password changed; no body.')},
    )
    def post(self, request):
        serializer = ChangePasswordSerializer(
            data=request.data, context={'request': request}
        )
        serializer.is_valid(raise_exception=True)
        serializer.save()
        return Response(status=status.HTTP_204_NO_CONTENT)


class PushSubscriptionView(APIView):
    """
    A browser registering to receive push notifications.

    No tenant: a subscription belongs to a device and the person using it, who
    may work for several tenants and wants one reminder stream for all of them.

    No unsubscribe here: a browser that turns reminders off calls
    PushSubscription.unsubscribe(), and the push service then answers 404 for
    that endpoint (RFC 8030), which `send_reminders` already handles. Removing
    ANOTHER device -- the old laptop the notices kept going to -- is
    PushDeviceView, by id.

    GET lists the caller's devices without their endpoints (a secret).

    PATCH is a subscribed browser saying it is still in use, on every launch.
    It never creates: a device removed from the list answers `registered: false`
    and unsubscribes itself. In the body, not a 404, because a proxy answers 404
    while the API redeploys and that must not silence anyone.
    """

    permission_classes = (IsAuthenticated,)

    @extend_schema(responses=PushDeviceSerializer(many=True))
    def get(self, request):
        devices = PushSubscription.objects.in_use().filter(user=request.user).order_by('-created_at')
        return Response(PushDeviceSerializer(devices, many=True).data)

    @extend_schema(
        request=PushSubscriptionSerializer,
        responses={204: OpenApiResponse(description='Subscription stored; no body.')},
    )
    def post(self, request):
        serializer = PushSubscriptionSerializer(
            data=request.data, context={'request': request}
        )
        serializer.is_valid(raise_exception=True)
        serializer.save()
        return Response(status=status.HTTP_204_NO_CONTENT)

    @extend_schema(request=PushSeenSerializer, responses=PushSeenSerializer)
    def patch(self, request):
        serializer = PushSeenSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        # The user too, like POST: a shared device follows whoever is signed in.
        registered = PushSubscription.objects.filter(
            endpoint=serializer.validated_data['endpoint']
        ).update(user=request.user, last_seen_at=timezone.now())
        return Response({'registered': bool(registered)})


class PushDeviceView(APIView):
    """
    Stop sending to one of the caller's devices: the one they no longer use,
    which a browser cannot unsubscribe from somewhere else. Someone else's
    device is a 404, not a 403, so ids do not reveal whose they are.
    """

    permission_classes = (IsAuthenticated,)

    @extend_schema(responses={204: OpenApiResponse(description='Device removed.')})
    def delete(self, request, pk):
        # A string in the route, so a caller without a session is told 401
        # before a malformed id is told 404.
        deleted = pk.isdigit() and PushSubscription.objects.filter(pk=pk, user=request.user).delete()[0]
        return Response(status=status.HTTP_204_NO_CONTENT if deleted else status.HTTP_404_NOT_FOUND)


class PushTestView(APIView):
    """
    A test notice to every device of the caller, now, so they can see it ring on
    the phone they actually carry. Not a Notification row: it is nobody's news,
    and the bell must not keep it.
    """

    permission_classes = (IsAuthenticated,)
    throttle_scope = 'push-test'

    @extend_schema(request=None, responses=PushTestResultSerializer)
    def post(self, request):
        # The sweep's own delivery, so a test proves exactly what real notices do
        # (and prunes a device the push service says is gone).
        from apps.scheduling.management.commands.send_reminders import Command

        payload = {
            'title': 'Aviso de prueba',
            'body': 'Si ves esto, los avisos de Kyo llegan a este dispositivo.',
            'url': '/perfil',
            'tag': 'push-test',
        }
        devices = list(PushSubscription.objects.in_use().filter(user=request.user))
        sent = sum(Command().deliver(device, payload) for device in devices)
        return Response({'sent': sent, 'devices': len(devices)})


class InvitationViewSet(TenantScopedModelViewSet):
    """
    Tenant admins provision their own staff here, scoped to the active tenant,
    without ever touching Django admin (which is not tenant-scoped). List and
    revoke act on pending invitations only; revoke keeps the row as history.
    """

    queryset = Invitation.objects.all()
    serializer_class = InvitationSerializer
    permission_classes = (IsAuthenticated, HasActiveMembership, IsTenantAdmin)
    # No update: an invitation is issued or revoked, never edited in place.
    http_method_names = ('get', 'post', 'delete', 'head', 'options')

    def get_queryset(self):
        return super().get_queryset().filter(status=Invitation.Status.PENDING)

    def perform_create(self, serializer):
        invitation = serializer.save(
            tenant=self.request.tenant, invited_by=self.request.membership
        )
        # Covers a re-invite too: create() returns the refreshed row, so its new
        # token gets mailed.
        send_invitation_email(invitation)

    def perform_destroy(self, invitation):
        invitation.status = Invitation.Status.REVOKED
        invitation.save(update_fields=['status', 'updated_at'])


class AcceptInvitationView(APIView):
    """Public: the token in the body is the credential, so no auth runs here."""

    authentication_classes = ()
    permission_classes = (AllowAny,)
    throttle_classes = (ScopedRateThrottle,)
    throttle_scope = 'accept-invitation'

    @extend_schema(
        request=AcceptInvitationSerializer,
        responses={204: OpenApiResponse(description='Membership created; no body.')},
    )
    def post(self, request):
        serializer = AcceptInvitationSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        serializer.save()
        return Response(status=status.HTTP_204_NO_CONTENT)


class SignupView(APIView):
    """
    Public. Answers the same whether or not the address has an account; the mail
    is what differs, so only the owner of the address learns which it was.
    """

    authentication_classes = ()
    permission_classes = (AllowAny,)
    throttle_classes = (ScopedRateThrottle,)
    throttle_scope = 'signup'

    @extend_schema(
        request=SignupSerializer,
        responses={202: OpenApiResponse(description='A mail is on its way; no body.')},
    )
    def post(self, request):
        serializer = SignupSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        user = CustomUser.objects.filter(email__iexact=serializer.validated_data['email']).first()
        if user is None:
            send_verification_email(signup.create_business(**serializer.validated_data))
        elif user.email_verified_at is None:
            send_verification_email(user)
        else:
            send_already_registered_email(user)
        return Response(status=status.HTTP_202_ACCEPTED)


class VerifyEmailView(APIView):
    """Public: the signed token is the credential, and using it is the first login."""

    authentication_classes = ()
    permission_classes = (AllowAny,)
    throttle_classes = (ScopedRateThrottle,)
    throttle_scope = 'accept-invitation'

    @extend_schema(request=TokenSerializer, responses=SessionSerializer)
    def post(self, request):
        serializer = TokenSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        user = signup.user_from_token(serializer.validated_data['token'])
        if user is None:
            raise Refused('This link is not valid anymore.', 'token_invalid')
        if not user.confirm_email():
            # A replayed link must not be a login: it may be sitting in an old mail.
            raise Refused('This email is already confirmed.', 'already_verified', status.HTTP_409_CONFLICT)
        return Response(session_for(user))


class ResendVerificationView(APIView):
    """Public, and answers the same for any address."""

    authentication_classes = ()
    permission_classes = (AllowAny,)
    throttle_classes = (ScopedRateThrottle,)
    throttle_scope = 'signup'

    @extend_schema(
        request=EmailSerializer,
        responses={204: OpenApiResponse(description='Sent if it was due; no body.')},
    )
    def post(self, request):
        serializer = EmailSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        user = CustomUser.objects.filter(
            email=serializer.validated_data['email'], email_verified_at__isnull=True,
        ).first()
        if user is not None:
            send_verification_email(user)
        return Response(status=status.HTTP_204_NO_CONTENT)


class PasswordResetView(APIView):
    """Public, and answers the same for any address."""

    authentication_classes = ()
    permission_classes = (AllowAny,)
    throttle_classes = (ScopedRateThrottle,)
    throttle_scope = 'signup'

    @extend_schema(
        request=EmailSerializer,
        responses={204: OpenApiResponse(description='Sent if the account exists; no body.')},
    )
    def post(self, request):
        serializer = EmailSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        user = CustomUser.objects.filter(email__iexact=serializer.validated_data['email'], is_active=True).first()
        if user is not None:
            send_password_reset_email(user)
        return Response(status=status.HTTP_204_NO_CONTENT)


class PasswordResetConfirmView(APIView):
    """Public: the uid and token are the credential. Signs in, like the verification link."""

    authentication_classes = ()
    permission_classes = (AllowAny,)
    throttle_classes = (ScopedRateThrottle,)
    throttle_scope = 'accept-invitation'

    @extend_schema(request=PasswordResetConfirmSerializer, responses=SessionSerializer)
    def post(self, request):
        serializer = PasswordResetConfirmSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        return Response(session_for(serializer.save()))


class MemberViewSet(mixins.ListModelMixin, mixins.UpdateModelMixin, viewsets.GenericViewSet):
    """
    Everyone with access to the active tenant, whether or not they are bookable,
    and the one place their role, agenda and access are changed.

    Not /api/professionals/, which answers "who may be booked" and therefore
    hides the receptionist and any admin who does not attend. An owner looking
    at their team needs to see the people, not the diary.

    Listed as a hierarchy rather than by insertion: owner first, then admins,
    then coordinators, then staff, alphabetically within each -- ordered in
    Python off the role choices so it cannot drift from the enum.

    PATCH only: who may change whom is MemberSerializer's (Membership.may_manage).
    """

    # Only for the schema generator, which has no tenant to scope by; every
    # request goes through get_queryset.
    queryset = Membership.objects.none()
    serializer_class = MemberSerializer
    permission_classes = (IsAuthenticated, HasActiveMembership, IsTenantAdmin)
    pagination_class = None
    http_method_names = ('get', 'patch', 'head', 'options')

    def get_queryset(self):
        return Membership.objects.select_related('user', 'tenant').filter(tenant=self.request.tenant)

    def get_serializer_context(self):
        # How many attend today, for each member's agenda_change.
        context = super().get_serializer_context()
        if getattr(self.request, 'tenant', None) is not None:
            context['professionals'] = Membership.professionals_for(self.request.tenant).count()
        return context

    def list(self, request, *args, **kwargs):
        rank = {role: index for index, role in enumerate(Membership.Role.values)}
        members = sorted(
            self.get_queryset(), key=lambda m: (rank.get(m.role, 99), m.display_name().lower()),
        )
        return Response(self.get_serializer(members, many=True).data)

    @extend_schema(request=MemberPhotoSerializer, responses=MemberPhotoSerializer)
    @action(
        detail=False, methods=['patch'], url_path='me',
        serializer_class=MemberPhotoSerializer, permission_classes=(IsAuthenticated, HasActiveMembership),
    )
    def me(self, request):
        """
        The caller's own photo in the active business. Any member, not only
        admins: a staff member must be able to put their own face up, and the
        detail route cannot let them, since nobody manages themselves.
        """
        serializer = self.get_serializer(request.membership, data=request.data, partial=True)
        serializer.is_valid(raise_exception=True)
        serializer.save()
        return Response(serializer.data)


class NotificationViewSet(NoHeuristicCacheMixin, mixins.ListModelMixin, viewsets.GenericViewSet):
    """
    A membership's own feed of things it needs to see. List only -- nothing is
    ever created through this API, only by a trigger elsewhere writing the row
    directly (see AppointmentViewSet.cancel).
    """

    serializer_class = NotificationSerializer
    permission_classes = (IsAuthenticated, HasActiveMembership)
    # Marking the bell read is not the business's work, and the bell is where
    # the "pay Kyo" notice lives: it must keep working in the read-only window.
    billing_exempt = True

    # Schema-only: drf-spectacular needs a class queryset to infer the model,
    # and get_queryset() below requires a real request (membership). .none()
    # so nothing leaks if get_queryset() is ever bypassed; it never runs in
    # normal request handling.
    queryset = Notification.objects.none()

    def get_queryset(self):
        return (
            Notification.objects
            .filter(recipient=self.request.membership)
            .select_related('actor__user', 'appointment__service')
            .prefetch_related('appointment__clients')
        )

    @extend_schema(
        request=None,
        responses={204: OpenApiResponse(description='Marked; no body.')},
    )
    @action(detail=False, methods=['post'])
    def mark_all_read(self, request):
        self.get_queryset().filter(read_at__isnull=True).update(read_at=timezone.now())
        return Response(status=status.HTTP_204_NO_CONTENT)

    @extend_schema(
        request=inline_serializer('MarkTurnRead', {'appointment': serializers.UUIDField()}),
        responses={204: OpenApiResponse(description='Marked; no body.')},
    )
    @action(detail=False, methods=['post'])
    def mark_turn_read(self, request):
        """Opening a turn reads what the bell said about it: the agenda's
        "changed" dot and the bell's unread row are the same fact."""
        field = serializers.UUIDField()
        appointment = field.run_validation(request.data.get('appointment'))
        self.get_queryset().filter(appointment_id=appointment, read_at__isnull=True).update(read_at=timezone.now())
        return Response(status=status.HTTP_204_NO_CONTENT)
