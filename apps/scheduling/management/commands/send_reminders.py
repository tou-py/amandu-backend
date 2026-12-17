"""
The sweep. Five things come due on the same tick and share one run:

  * a signup nobody confirmed in a week, which is dropped with its business;
  * a tenant whose paid period ran out, which loses access;
  * a business's morning plan digest -- who owes, what falls due soon -- for
    its owners and admins, once a day from 05:00 in ITS timezone;
  * a reminder of the appointment a professional is about to give;
  * a Notification row nobody has been told about yet -- a teammate cancelling
    a slot that was not theirs (AppointmentViewSet.cancel), a request from the
    public page and its answer (apps/scheduling/notify.py), or the digest
    above.

Kept in one command, under a name that only says "reminders", deliberately: the
cron entry lives in Dokploy's UI, not in this repo, and a second command means a
second entry somebody has to remember to create. One tick, one lock, one place
that can be misconfigured. `help` below says what it actually does.

WHERE THE SCHEDULE LIVES, because it is not in this repo and nothing here will
tell you it is missing: Dokploy > the API application > Schedule Jobs, running
`python manage.py send_reminders` inside the container every 5 minutes. That
cadence is what LOCK_TIMEOUT below is sized against, and a redeploy from scratch
does NOT recreate it -- an empty schedule looks exactly like a working one from
in here, silently. If reminders stop, check that entry exists before reading a
line of this file.

It is a sweep, not a queue: it asks the database what is due and sends it. There
is no job per appointment, on purpose:

  * the agenda lets anyone drag an appointment to a new time, and a scheduled job
    would have to be found and rewritten on every move;
  * a job that was due while the process was down is lost, whereas a sweep that
    missed its turn simply catches it on the next run.

Late is the failure mode, never silent and never twice. `reminder_sent_at`,
`Notification.pushed_at` and `Tenant.plan_digest_date` are what make the second
guarantee hold no matter how often this runs.
"""
import json
from datetime import timedelta
from zoneinfo import ZoneInfo

from django.conf import settings
from django.core.cache import cache
from django.core.management.base import BaseCommand, CommandError
from django.db import transaction
from django.db.models.deletion import ProtectedError
from django.db.models import DateTimeField, ExpressionWrapper, F, Prefetch
from django.utils import timezone
from pywebpush import WebPushException, webpush

from apps.accounts import signup
from apps.accounts.models import Membership, Notification, PushSubscription
from apps.scheduling import billing
from apps.scheduling import notify
from apps.scheduling.models import Appointment
from apps.tenancy import pricing
from apps.tenancy.models import Tenant

# RFC 8030 mandates 404 when the subscription has expired. Push services also
# answer 410 for one that was removed at the other end. Both mean the same thing
# here: that browser is gone and the row is now garbage.
DEAD_SUBSCRIPTION = (404, 410)

# A single unresponsive push endpoint used to hang this command forever (no
# request timeout was set), and the schedule keeps firing every 5
# minutes regardless -- each overlapping run held its own DB connection open,
# so delay crept up run after run until connections were exhausted and
# reminders stopped outright. The lock makes an overlapping tick a no-op
# instead of another process piling on top of the stuck one; the timeout
# below is what stops a run from getting stuck in the first place.
LOCK_KEY = 'send_reminders_lock'
LOCK_TIMEOUT = 240  # seconds -- expires before the next tick even if a run wedges
PUSH_TIMEOUT = 10  # seconds -- passed straight to requests.post via pywebpush

# The local hour the plan digest may go out from. Fixed, like the due-soon
# window: "the start of the business's day" is the whole requirement.
DIGEST_HOUR = 5

# How long a public request may wait on its professional before the shop's
# managers hear about it. It holds its slot the whole time.
ESCALATE_AFTER = timedelta(hours=2)
# Local hours a manager may be told about a waiting request: never at night.
WAKING_HOURS = range(8, 21)
EXPIRED_REASON = 'Vencida sin respuesta'


def with_access(member):
    """
    Filters keeping only rows whose `member` (a path to a Membership) can still
    open the agenda. Losing access does not unsubscribe their phone, and every
    push names clients: whoever the API refuses must not be sent them either.
    """
    return {
        f'{member}__status': Membership.Status.ACTIVE,
        f'{member}__user__is_active': True,
        f'{member}__tenant__status': Tenant.Status.ACTIVE,
    }


def devices_in_use(member):
    return Prefetch(
        f'{member}__user__push_subscriptions', queryset=PushSubscription.objects.in_use()
    )


class Command(BaseCommand):
    help = (
        'Suspend lapsed tenants, file the daily plan digest, push appointment '
        'reminders that have come due and any notification not yet delivered. '
        'Safe to run repeatedly.'
    )

    def handle(self, *args, **options):
        # First, and outside both the VAPID guard and the lock, on purpose:
        # collecting money must not depend on push being configured, and a single
        # idempotent UPDATE has nothing to serialise -- an overlapping tick
        # matches zero rows the second time.
        self._run_billing()
        try:
            signup.sweep_unverified()
        except ProtectedError as exc:
            # Someone hand-loaded turnos into a signup never confirmed. Not worth
            # stopping every reminder on this tick for: say so and carry on.
            self.stderr.write(f'Unverified signups kept: {exc}')
        # Also before the VAPID guard: the digest is a Notification row, and the
        # in-app feed is how a device that never allowed push still sees it. The
        # push half below picks the rows up on this same tick.
        self._run_digest()
        self._run_billing_notice()
        # Rows too, like the digest: the bell shows them without push.
        self._run_requests()

        if not cache.add(LOCK_KEY, True, LOCK_TIMEOUT):
            self.stdout.write('Another send_reminders run is still in progress; skipping.')
            return
        try:
            if settings.VAPID_PRIVATE_KEY and settings.VAPID_SUBJECT:
                self._run()
                self._run_notifications()
        finally:
            cache.delete(LOCK_KEY)

        if not (settings.VAPID_PRIVATE_KEY and settings.VAPID_SUBJECT):
            # Loud here rather than at boot: the API must serve an agenda without
            # push configured, but a cron that silently sends nothing every five
            # minutes is a feature that looks installed and is not.
            raise CommandError(
                'VAPID_PRIVATE_KEY and VAPID_SUBJECT are unset; push is not configured.'
            )

    def _run_billing(self):
        """
        Cut off tenants whose paid period ended. `paid_until` is a date in the
        tenant's own calendar sense, so the comparison is against today, not now:
        a tenant paid through the 31st works all of the 31st.

        One direction only, and that asymmetry is the point. Suspending is safe
        to automate because SUSPENDED keeps the data intact and a payment undoes
        it. Reactivating is NOT: SUSPENDED also means "under review", so a rule
        that restored access on a future `paid_until` would quietly hand the
        platform back to a tenant we cut off for a reason that was never money.
        Lifting it stays a human decision, made in the admin by the same person
        who confirms the transfer.
        """
        # update() is deliberate over save(): it is one statement, it cannot race
        # with whatever else is editing the tenant, and it never loads a row it
        # only means to flag. auto_now does not fire on update(), hence the
        # explicit updated_at -- without it a suspension leaves no trace in time.
        suspended = Tenant.objects.filter(
            status=Tenant.Status.ACTIVE,
            # NULL never satisfies a comparison, which is exactly the wanted
            # behaviour: a tenant with no paid_until is never swept. The window
            # in between is read-only (pricing.billing_state), not suspended:
            # today's clients can still be looked up while the transfer lands.
            paid_until__lt=timezone.localdate() - timedelta(days=pricing.READ_ONLY_DAYS),
        ).update(status=Tenant.Status.SUSPENDED, updated_at=timezone.now())

        if suspended:
            # Silent on the ordinary tick (this runs every 5 minutes), loud when
            # somebody actually lost access.
            self.stdout.write(f'{suspended} tenant(s) suspended for non-payment.')

    def _run_digest(self):
        """
        File the plan digest for every business whose local morning has come,
        once per local day.

        The day is CLAIMED before anything is sent, with one conditional UPDATE
        ("set to today where not already today"): two overlapping runs cannot
        both get the row back, so only one sends. Claim first, send second, on
        purpose -- a crash between the two loses that day's digest, and the same
        figures are still on Por cobrar; the other order risks two digests,
        which is exactly what this sweep promises never to do. A morning missed
        while the server was down is claimed on the first run back, late.
        """
        filed = 0
        # Only businesses that sell plans: a salon charging per turn has nothing
        # to be woken up about, and is never even claimed. And only those with
        # Cobros: the digest opens a screen they would otherwise not have.
        tenants = Tenant.objects.filter(
            addon_cobros=True, scheduling_subscription_set__isnull=False
        ).distinct()
        for tenant in tenants:
            now = timezone.localtime(timezone=ZoneInfo(tenant.timezone))
            if now.hour < DIGEST_HOUR:
                continue
            today = now.date()
            claimed = (
                Tenant.objects.filter(pk=tenant.pk)
                .exclude(plan_digest_date=today)  # NULL included: never claimed
                .update(plan_digest_date=today)
            )
            if not claimed:
                continue
            owed = billing.receivables(tenant)
            if not (owed['standing']['overdue'] or owed['standing']['due_soon']):
                # Claimed and silent: a digest saying "nothing" every morning
                # trains people to ignore the one that matters.
                continue
            notify.notify(notify.DIGEST, tenant=tenant)
            filed += 1
        if filed:
            self.stdout.write(f'{filed} plan digest(s) filed.')

    def _run_billing_notice(self):
        """
        Tell the owner, once a day, that paying Kyo is due or late: from
        NOTICE_DAYS before paid_until until the sweep suspends. The owner only --
        the bill is the business's, and staff learn about it from the read-only
        strip if it comes to that.

        Same claim-then-send as the digest, on billing_notice_date, so
        overlapping runs file it once. The server's date, like the sweep's.
        """
        today = timezone.localdate()
        filed = 0
        tenants = Tenant.objects.filter(
            status=Tenant.Status.ACTIVE,
            paid_until__lte=today + timedelta(days=pricing.NOTICE_DAYS),
        ).exclude(billing_notice_date=today)
        for tenant in tenants:
            if pricing.billing_state(tenant, today) not in (pricing.DUE, pricing.READ_ONLY):
                continue
            claimed = (
                Tenant.objects.filter(pk=tenant.pk)
                .exclude(billing_notice_date=today)
                .update(billing_notice_date=today)
            )
            if not claimed:
                continue
            notify.notify(notify.BILLING_DUE, tenant=tenant)
            filed += 1
        if filed:
            self.stdout.write(f'{filed} billing notice(s) filed.')

    def _run_requests(self):
        """
        Public requests nobody answered. One whose hour has passed is turned
        down for the shop -- it held a slot nobody can use now, and the client
        is owed an answer. One waiting longer than ESCALATE_AFTER is put to the
        owner, admins and coordinators, once, in the shop's waking hours.

        Each row is claimed with a conditional UPDATE before anything is filed,
        so an overlapping tick (this runs outside the lock) files nothing twice.
        """
        now = timezone.now()
        expired = Appointment.objects.filter(
            status=Appointment.Status.PENDING, start__lte=now,
        ).select_related('tenant', 'service', 'professional__user')
        for appointment in expired:
            with transaction.atomic():
                claimed = Appointment.objects.filter(
                    pk=appointment.pk, status=Appointment.Status.PENDING,
                ).update(
                    status=Appointment.Status.CANCELLED, cancelled_at=now,
                    cancellation_reason=EXPIRED_REASON, updated_at=now,
                )
                if claimed:
                    notify.notify(notify.EXPIRED, appointment=appointment)

        waiting = Appointment.objects.filter(
            status=Appointment.Status.PENDING,
            escalated_at__isnull=True,
            created_at__lte=now - ESCALATE_AFTER,
        ).select_related('tenant')
        filed = 0
        for appointment in waiting:
            local_hour = timezone.localtime(now, ZoneInfo(appointment.tenant.timezone)).hour
            if local_hour not in WAKING_HOURS:
                continue
            with transaction.atomic():
                claimed = Appointment.objects.filter(
                    pk=appointment.pk, escalated_at__isnull=True,
                ).update(escalated_at=now)
                if not claimed:
                    continue
                notify.notify(notify.WAITING, appointment=appointment)
                filed += 1
        if filed:
            self.stdout.write(f'{filed} waiting request(s) escalated.')

    def _run(self):
        now = timezone.now()
        due = (
            Appointment.objects.filter(
                status=Appointment.Status.SCHEDULED,
                reminder_sent_at__isnull=True,
                # Never announce something that already started. This is also what
                # lets the lower bound stay open: an appointment whose moment
                # passed while the cron was down still gets its late reminder, and
                # one whose time has come and gone drops out on its own.
                start__gt=now,
                **with_access('professional'),
            )
            .annotate(
                # Subtracted by Postgres as timestamptz - interval. Doing it here
                # rather than in Python is what keeps this ONE query when every
                # user has a different lead time.
                notify_at=ExpressionWrapper(
                    F('start') - F('professional__user__reminder_lead'),
                    output_field=DateTimeField(),
                )
            )
            .filter(notify_at__lte=now)
            .select_related('professional__user', 'service', 'tenant')
            .prefetch_related('clients', devices_in_use('professional'))
        )

        due_count = reminded = 0
        for appointment in due:
            due_count += 1
            subscriptions = appointment.professional.user.push_subscriptions.all()
            if not subscriptions:
                # Nobody to tell. Deliberately NOT marked as sent: if this person
                # allows notifications ten minutes from now, they should still get
                # the reminder for a turn that has not happened yet.
                continue

            payload = self.payload(appointment)
            # High: worthless once the turn starts, and Android may hold a normal
            # one until the phone wakes up on its own.
            if self.deliver_all(subscriptions, payload, urgency='high'):
                appointment.reminder_sent_at = timezone.now()
                appointment.save(update_fields=['reminder_sent_at', 'updated_at'])
                reminded += 1

        self.stdout.write(f'{due_count} due, {reminded} reminded.')

    def _run_notifications(self):
        """
        The second half of the tick: rows written by the API that nobody has been
        told about outside the app.

        This is what makes a cancellation reach a closed phone. The bell in the
        app polls and covers the case where someone is already looking; a push is
        the only channel that reaches a device with no page open, which is the
        whole point of the service worker existing.
        """
        pending = (
            Notification.objects
            .filter(pushed_at__isnull=True, **with_access('recipient'))
            .select_related(
                'recipient__user', 'actor__user', 'appointment__service', 'appointment__tenant',
            )
            .prefetch_related(devices_in_use('recipient'))
        )

        due_count = pushed = 0
        for notification in pending:
            due_count += 1
            subscriptions = notification.recipient.user.push_subscriptions.all()
            if not subscriptions:
                # Same rule as a reminder with nobody to tell: NOT marked as
                # pushed, so allowing notifications later still delivers what is
                # waiting. `read_at` is the escape hatch for a row that is never
                # going to be pushed -- seeing it in the app retires it.
                continue

            payload = self.notification_payload(notification)
            if self.deliver_all(subscriptions, payload):
                notification.pushed_at = timezone.now()
                notification.save(update_fields=['pushed_at'])
                pushed += 1

        self.stdout.write(f'{due_count} notification(s) pending, {pushed} pushed.')

    def payload(self, appointment):
        """
        What the service worker will show. Times are rendered in the TENANT's zone,
        not the server's and not the reader's: "10:30" has to mean the 10:30
        written in the agenda, whatever timezone the phone is in.
        """
        local_start = appointment.start.astimezone(ZoneInfo(appointment.tenant.timezone))
        clients = ', '.join(client.name for client in appointment.clients.all())
        return {
            'title': f'Turno a las {local_start:%H:%M}',
            'body': f'{appointment.service.name}' + (f' · {clients}' if clients else ''),
            # The service worker opens this on click. Relative so it works on
            # whatever origin the app is deployed to.
            'url': self.turn_url(appointment),
            # Per appointment, which is what sw.js's comment always claimed this
            # was and what the constant default never delivered: two different
            # slots due on the same sweep collapsed into one visible notification,
            # because a shared tag means "replace", not "stack".
            'tag': f'appointment-{appointment.pk}',
            # A phone can still sit on a push past its ttl. Shown after `start`,
            # the service worker swaps the title for this one.
            'start': appointment.start.isoformat(),
            'late_title': f'Este turno era a las {local_start:%H:%M}',
        }

    @staticmethod
    def turn_url(appointment):
        """The agenda with that turn open, as the in-app inbox links it
        (turnLink in the frontend). The agenda alone once the turn is gone."""
        return f'/?turno={appointment.pk}' if appointment else '/'

    def notification_payload(self, notification):
        if notification.verb == Notification.Verb.PLAN_DIGEST:
            return self.digest_payload(notification)
        if notification.verb == Notification.Verb.BILLING_DUE:
            return self.billing_payload(notification)
        if notification.verb == Notification.Verb.APPOINTMENT_CANCELLED:
            return self.cancellation_payload(notification)
        return self.request_payload(notification)

    # What a request and its answers say. Before these existed, every verb that
    # was not the digest went out as "Turno cancelado" -- a new request told
    # its professional that somebody had cancelled.
    REQUEST_TITLES = {
        Notification.Verb.APPOINTMENT_REQUESTED: 'Nuevo pedido de turno',
        Notification.Verb.APPOINTMENT_CONFIRMED: 'Turno confirmado',
        Notification.Verb.APPOINTMENT_REJECTED: 'Pedido rechazado',
        Notification.Verb.APPOINTMENT_BOOKED: 'Turno nuevo',
        Notification.Verb.APPOINTMENT_RESCHEDULED: 'Turno movido',
        Notification.Verb.APPOINTMENT_UPDATED: 'Turno modificado',
        Notification.Verb.APPOINTMENT_REASSIGNED: 'Turno reasignado',
        Notification.Verb.APPOINTMENT_REQUEST_WAITING: 'Solicitud sin responder',
    }
    # What the actor did, for the body. Rejected is the fallback, as before.
    ACTOR_VERBS = {
        Notification.Verb.APPOINTMENT_CONFIRMED: 'confirmó',
        Notification.Verb.APPOINTMENT_BOOKED: 'te agendó',
        Notification.Verb.APPOINTMENT_RESCHEDULED: 'movió',
        Notification.Verb.APPOINTMENT_UPDATED: 'modificó',
        Notification.Verb.APPOINTMENT_REASSIGNED: 'reasignó',
    }

    def request_payload(self, notification):
        """
        A request off the public page, or a teammate's answer to one. Like a
        cancellation, the appointment may be gone by now and the title has to
        stand without it.
        """
        appointment = notification.appointment
        if appointment is None:
            body = 'Un pedido de turno del sitio.'
        else:
            local_start = appointment.start.astimezone(ZoneInfo(appointment.tenant.timezone))
            body = f'{appointment.service.name} del {local_start:%d/%m a las %H:%M}'
            clients = ', '.join(client.name for client in appointment.clients.all())
            # Who came in or left says more than the roster it left behind.
            if notification.detail:
                body += f' · {notification.detail}'
            elif clients:
                body += f' · {clients}'
            body += '.'
        if notification.actor:
            verb = self.ACTOR_VERBS.get(notification.verb, 'rechazó')
            body = f'{notification.actor.display_name()} {verb}: {body}'
        return {
            'title': self.REQUEST_TITLES[notification.verb],
            'body': body,
            'url': self.turn_url(appointment),
            'tag': f'notification-{notification.pk}',
        }

    def billing_payload(self, notification):
        """Worked out now, like the digest: a push delivered after the transfer
        was registered must not still say it is due."""
        tenant = notification.recipient.tenant
        state = pricing.billing_state(tenant, timezone.localdate())
        if state == pricing.READ_ONLY:
            body = 'La cuenta está en solo lectura. Pagá para seguir cargando turnos.'
        elif state == pricing.DUE:
            body = f'Tu mes de Kyo vence el {tenant.paid_until:%d/%m}.'
        else:
            body = 'Tu cuenta de Kyo está al día.'
        return {
            'title': 'Pago de Kyo',
            'body': body,
            'url': '/negocio',
            'tag': f'notification-{notification.pk}',
        }

    def digest_payload(self, notification):
        """
        Who owes, in figures worked out NOW rather than stored on the row: a
        push that waited for a device to subscribe must not announce debts that
        were paid in the meantime. Opens Por cobrar, where the same rows are.

        ponytail: receivables are recomputed per recipient, so an owner and an
        admin cost two. Cache per tenant if a business grows a crowd of admins.
        """
        owed = billing.receivables(notification.recipient.tenant)
        debtors = owed['standing']['overdue']
        parts = []
        if debtors:
            # Guaraníes are written with dots between thousands.
            amount = f"{owed['total']:,}".replace(',', '.')
            parts.append(
                f'1 cliente debe Gs. {amount}.' if debtors == 1
                else f'{debtors} clientes deben Gs. {amount}.'
            )
        if owed['standing']['due_soon']:
            soon = owed['standing']['due_soon']
            parts.append(
                f'1 mensualidad vence en {billing.DUE_SOON_DAYS} días.' if soon == 1
                else f'{soon} mensualidades vencen en {billing.DUE_SOON_DAYS} días.'
            )
        return {
            'title': 'Cobros',
            'body': ' '.join(parts),
            # Cobros, showing who owes (the old /por-cobrar redirects there).
            'url': '/cobros?estado=vencido',
            'tag': f'notification-{notification.pk}',
        }

    def cancellation_payload(self, notification):
        """
        A cancellation, said the way the person needs to hear it: whose slot,
        when it was, and who called it off. The appointment is SET_NULL, so every
        detail hangs off a row that may already be gone -- the title has to stand
        on its own without it.
        """
        appointment = notification.appointment
        actor = notification.actor.display_name() if notification.actor else 'Alguien del equipo'

        if appointment is None:
            body = f'{actor} canceló un turno tuyo.'
        else:
            local_start = appointment.start.astimezone(ZoneInfo(appointment.tenant.timezone))
            body = f'{actor} canceló {appointment.service.name} del {local_start:%d/%m a las %H:%M}.'

        return {
            'title': 'Turno cancelado',
            'body': body,
            'url': self.turn_url(appointment),
            # Per row: two cancellations must not replace each other, which is
            # exactly what a shared tag would do.
            'tag': f'notification-{notification.pk}',
        }

    def deliver_all(self, subscriptions, payload, urgency='normal'):
        """
        Try every device this person registered; True when at least one accepted.

        One acceptance marks the row as sent and no later sweep returns to it, so
        a device that failed beside it gets its second chance here. When all
        failed the row stays unsent and the next sweep is the retry.

        ponytail: one immediate retry, so an outage of one push service still
        loses that device's notice. Track delivery per device if logs show it.
        """
        failed = [one for one in subscriptions if not self.deliver(one, payload, urgency)]
        if len(failed) == len(subscriptions):
            return False
        for subscription in failed:
            if subscription.pk:  # None once deliver() pruned it
                self.deliver(subscription, payload, urgency)
        return True

    def deliver(self, subscription, payload, urgency='normal'):
        """True when the push service accepted the message. Prunes the
        subscription when it answers that the browser is gone."""
        try:
            webpush(
                subscription_info=subscription.subscription_info,
                data=json.dumps(payload),
                vapid_private_key=settings.VAPID_PRIVATE_KEY,
                vapid_claims={'sub': settings.VAPID_SUBJECT},
                # WNS (Edge/Windows) rejects TTL=0 with 400; FCM and Mozilla accept it.
                ttl=1800,
                headers={'Urgency': urgency},
                # Unset, this waited on the TCP connection forever: one endpoint
                # that accepts the connection and never answers used to freeze
                # the whole sweep, appointment after appointment, run after run.
                timeout=PUSH_TIMEOUT,
            )
            return True
        except WebPushException as exc:
            status = exc.response.status_code if exc.response is not None else None
            if status in DEAD_SUBSCRIPTION:
                subscription.delete()
                # Not a failure worth reporting: this is the documented way a
                # subscription ends, and deleting it IS handling it.
                return False
            # The endpoint is a secret, so it never reaches this line.
            self.stderr.write(
                f'Push to user {subscription.user_id} failed with {status or exc}.'
            )
            return False
        except Exception as exc:
            # A timeout, DNS failure, or any other transport error raises here,
            # not as a WebPushException -- and used to propagate straight out
            # of this loop, aborting every appointment still waiting behind it.
            # This subscription stays intact and gets retried next run.
            self.stderr.write(
                f'Push to user {subscription.user_id} errored with {exc!r}.'
            )
            return False
