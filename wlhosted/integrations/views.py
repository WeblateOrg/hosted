#
# Copyright © Michal Čihař <michal@weblate.org>
#
# This file is part of Weblate <https://weblate.org/>
#
# This program is free software: you can redistribute it and/or modify
# it under the terms of the GNU General Public License as published by
# the Free Software Foundation, either version 3 of the License, or
# (at your option) any later version.
#
# This program is distributed in the hope that it will be useful,
# but WITHOUT ANY WARRANTY; without even the implied warranty of
# MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.  See the
# GNU General Public License for more details.
#
# You should have received a copy of the GNU General Public License
# along with this program.  If not, see <https://www.gnu.org/licenses/>.
#
from __future__ import annotations

import logging
import re
from functools import partial
from typing import TYPE_CHECKING, Any

from django.conf import settings
from django.contrib.auth.decorators import login_required
from django.core.exceptions import BadRequest, ValidationError
from django.core.signing import BadSignature, SignatureExpired, dumps, loads
from django.db import IntegrityError, transaction
from django.http import HttpResponseRedirect, JsonResponse
from django.shortcuts import redirect
from django.urls import reverse
from django.utils import timezone
from django.utils.dateparse import parse_datetime
from django.utils.decorators import method_decorator
from django.utils.translation import gettext as _
from django.views.decorators.cache import never_cache
from django.views.decorators.csrf import csrf_exempt
from django.views.decorators.http import require_POST
from django.views.generic.edit import FormView
from weblate.accounts.flows import PASSWORD_RESET_SCOPE_WEBLATE_SERVICES
from weblate.accounts.models import EXTERNAL_CREATE_ACTIVITY, AuditLog
from weblate.accounts.views import send_password_reset_email
from weblate.auth.models import User
from weblate.billing.models import Billing, Plan
from weblate.utils import messages
from weblate.utils.views import show_form_errors

from wlhosted.integrations.authority import allows_local, checkout_url, local_target
from wlhosted.integrations.entitlements import (
    ENTITLEMENT_SALT,
    EntitlementError,
    apply_entitlement,
)
from wlhosted.integrations.forms import (
    BillingForm,
    ChooseBillingForm,
    EnsureHostedUserForm,
)
from wlhosted.integrations.models import (
    UserSyncState,
    checkout_billings,
    get_user_sync_payload,
    handle_received_payment,
    legacy_payment,
    log_rejected_payment,
    matches_billing_customer,
    purchasable_billings,
)
from wlhosted.integrations.ownership import Owner, ownership
from wlhosted.integrations.utils import get_origin
from wlhosted.payments.models import Payment

if TYPE_CHECKING:
    from django.http import HttpResponse, HttpResponseBase
    from weblate.auth.models import AuthenticatedHttpRequest


USER_SYNC_SALT = "weblate.user-sync"
USER_SYNC_RESPONSE_SALT = "weblate.user-sync-response"
USER_ENSURE_SALT = "weblate.user-ensure"
USER_ENSURE_RESPONSE_SALT = "weblate.user-ensure-response"
USERNAME_ALLOWED_RE = re.compile(r"[^\w.@+-]+")


def can_access_payment(user: User, payment: Payment) -> bool:
    if ownership(payment) != Owner.HOSTED:
        return False
    if legacy_payment(payment):
        return payment.customer.user_id == user.pk
    return (
        matches_billing_customer(payment)
        and checkout_billings(user).filter(pk=payment.extra.get("billing")).exists()
    )


def get_default_billing(user: User) -> Billing | None:
    """Get trial billing for user to be upgraded."""
    billings = purchasable_billings(user).filter(state=Billing.STATE_TRIAL)
    if billings.count() == 1:
        return billings[0]
    return None


def get_username_max_length() -> int:
    max_length = User._meta.get_field("username").max_length  # pylint: disable=protected-access
    return int(max_length or 150)


def normalize_username(username: str) -> str:
    result = USERNAME_ALLOWED_RE.sub("-", username.strip())
    return (result or "weblate-user")[: get_username_max_length()]


def make_unique_username(email: str) -> str:
    username = normalize_username(email.strip().casefold().rsplit("@", 1)[0])
    if not User.objects.filter(username__iexact=username).exists():
        return username
    max_length = get_username_max_length()
    counter = 1
    while True:
        suffix = f"-{counter}"
        candidate = f"{username[: max_length - len(suffix)]}{suffix}"
        if not User.objects.filter(username__iexact=candidate).exists():
            return candidate
        counter += 1


def get_hosted_user_by_email(email: str) -> User | None:
    users = list(User.objects.filter(email__iexact=email).order_by("pk")[:2])
    if len(users) > 1:
        raise BadRequest("Multiple hosted users use this e-mail address")
    if users:
        return users[0]
    return None


def ensure_hosted_user(request, email: str, full_name: str) -> tuple[User, bool]:
    if user := get_hosted_user_by_email(email):
        return user, False

    for attempt in range(2):
        try:
            with transaction.atomic():
                if user := get_hosted_user_by_email(email):
                    return user, False
                username = make_unique_username(email)
                if user := get_hosted_user_by_email(email):
                    return user, False
                user = User.objects.create_user(
                    username=username,
                    email=email,
                    full_name=full_name,
                )
                AuditLog.objects.create(user, None, EXTERNAL_CREATE_ACTIVITY)
                transaction.on_commit(
                    partial(
                        send_password_reset_email,
                        request,
                        user,
                        email=email,
                        scope=PASSWORD_RESET_SCOPE_WEBLATE_SERVICES,
                    )
                )
                return user, True
        except IntegrityError:
            if user := get_hosted_user_by_email(email):
                return user, False
            if attempt:
                raise

    raise BadRequest("Could not create hosted user")


class InvalidSignatureError(BadRequest):
    pass


def get_signed_payload(
    request, salt: str, *, fallback_keys: list[str | bytes] | None = None
) -> dict:
    if not settings.PAYMENT_SECRET:
        raise BadRequest("Integrations API is disabled")

    try:
        payload = loads(
            request.POST.get("payload", ""),
            key=settings.PAYMENT_SECRET,
            fallback_keys=fallback_keys,
            max_age=300,
            salt=salt,
        )
    except (BadSignature, SignatureExpired) as error:
        raise InvalidSignatureError("Invalid signature") from error
    except ValueError as error:
        raise BadRequest("Invalid payload") from error
    if not isinstance(payload, dict):
        raise BadRequest("Invalid payload")
    return payload


def entitlement_error(
    code: str, status: int, revision: int | None = None
) -> JsonResponse:
    body: dict[str, object] = {"error": code, "retryable": status >= 500}
    if revision is not None:
        body["current_revision"] = revision
    return JsonResponse(body, status=status)


@csrf_exempt
@never_cache
def api_entitlements(request) -> JsonResponse:
    if request.method != "POST":
        response = entitlement_error("method_not_allowed", 405)
        response["Allow"] = "POST"
        return response
    if not settings.PAYMENT_ENTITLEMENT_ENABLED:
        return entitlement_error("entitlements_disabled", 503)
    if not settings.PAYMENT_SECRET:
        return entitlement_error("not_configured", 503)
    return receive_entitlement(request)


def receive_entitlement(request) -> JsonResponse:
    try:
        # Django's SECRET_KEY_FALLBACKS are unrelated to the payment secret.
        payload = get_signed_payload(request, ENTITLEMENT_SALT, fallback_keys=[])
    except InvalidSignatureError:
        return entitlement_error("invalid_signature", 403)
    except BadRequest:
        return entitlement_error("invalid_payload", 400)

    try:
        status = apply_entitlement(payload)
    except EntitlementError as error:
        return entitlement_error(error.code, error.status, error.revision)
    except Exception:
        logging.getLogger(__name__).exception("Failed to apply Hosted entitlement")
        return entitlement_error("application_failed", 503)
    return JsonResponse(
        {
            "billing": payload["billing"],
            "service": payload["service"],
            "revision": payload["revision"],
            "status": status,
        }
    )


@csrf_exempt
@require_POST
@never_cache
def api_users(request):
    payload = get_signed_payload(request, USER_SYNC_SALT)

    since = payload.get("since")
    if since not in (None, ""):
        if not isinstance(since, str):
            raise BadRequest("Invalid cursor")
        since_dt = parse_datetime(since)
        if since_dt is None or timezone.is_naive(since_dt):
            raise BadRequest("Invalid cursor")
        now = timezone.now()
        if since_dt > now:
            raise BadRequest("Invalid cursor")
        sync_states = list(
            UserSyncState.objects.filter(updated__gt=since_dt)
            .select_related("user")
            .order_by("user_id")
        )
        users = [sync_state.user for sync_state in sync_states]
        cursor = max(
            (sync_state.updated for sync_state in sync_states),
            default=since_dt,
        )
    else:
        cursor = timezone.now()
        users = list(User.objects.order_by("pk"))

    response_payload = {
        "cursor": cursor.isoformat(),
        "users": [get_user_sync_payload(user) for user in users],
    }
    return JsonResponse(
        {
            "payload": dumps(
                response_payload,
                key=settings.PAYMENT_SECRET,
                salt=USER_SYNC_RESPONSE_SALT,
            )
        }
    )


@csrf_exempt
@require_POST
@never_cache
def api_user_ensure(request):
    payload = get_signed_payload(request, USER_ENSURE_SALT)
    form = EnsureHostedUserForm(payload)
    if not form.is_valid():
        raise BadRequest("Invalid user payload")

    user, created = ensure_hosted_user(
        request,
        form.cleaned_data["email"],
        form.cleaned_data["full_name"],
    )
    response_payload = {
        "created": created,
        "user": get_user_sync_payload(user),
    }
    return JsonResponse(
        {
            "payload": dumps(
                response_payload,
                key=settings.PAYMENT_SECRET,
                salt=USER_ENSURE_RESPONSE_SALT,
            )
        }
    )


@method_decorator(login_required, name="dispatch")
class CreateBillingView(FormView):
    template_name = "hosted/create.html"
    form_class = BillingForm
    request: AuthenticatedHttpRequest

    def get_form_kwargs(self):
        result = super().get_form_kwargs()
        if self.request.method == "GET" and "do" in self.request.GET:
            result["data"] = self.request.GET
        result["user"] = self.request.user
        return result

    def handle_payment(self, request: AuthenticatedHttpRequest) -> HttpResponseBase:
        try:
            payment = Payment.objects.get(
                uuid=request.GET["payment"],
                customer__origin=get_origin(),
            )
        except (Payment.DoesNotExist, ValidationError):
            payment = None
        if payment is None or not can_access_payment(request.user, payment):
            messages.error(request, _("No matching payment found."))
            return redirect("create-billing")

        if payment.state in (Payment.ACCEPTED, Payment.PROCESSED):
            return self.received_payment(request, payment)

        if payment.state == Payment.PENDING:
            messages.info(
                request,
                _(
                    "Thank you for purchasing a hosting plan, the payment for it is "
                    "pending and will be processed in the background."
                ),
            )
            return redirect("billing")

        if payment.state == Payment.NEW:
            return self.resume_payment(request, payment)

        if payment.state == Payment.REJECTED:
            with transaction.atomic(using="payments_db"):
                payment = Payment.objects.select_for_update().get(pk=payment.pk)
                if payment.state != Payment.REJECTED or not can_access_payment(
                    request.user, payment
                ):
                    return redirect("billing")
                log_rejected_payment(payment)
            messages.error(
                request,
                _("The payment was rejected: {}").format(
                    payment.details.get("reject_reason", _("Unknown reason"))
                ),
            )
        return redirect("create-billing")

    def received_payment(
        self, request: AuthenticatedHttpRequest, payment: Payment
    ) -> HttpResponseBase:
        if payment.state == Payment.ACCEPTED:
            handle_received_payment(payment)
            payment.refresh_from_db()
            if not can_access_payment(request.user, payment):
                return redirect("create-billing")
        if (
            payment.extra.get("hosted_reconciliation_required")
            or payment.state != Payment.PROCESSED
        ):
            messages.info(
                request,
                _(
                    "Your payment was received and needs review. Your hosting plan has not changed."
                ),
            )
        else:
            messages.success(
                request,
                _("Thank you for purchasing a hosting plan, it is now active."),
            )
        return redirect("billing")

    @transaction.atomic
    @transaction.atomic(using="payments_db")
    def resume_payment(
        self, request: AuthenticatedHttpRequest, payment: Payment
    ) -> HttpResponseBase:
        if not local_target(payment.extra):
            return redirect("billing")
        fresh = Payment.objects.select_for_update().get(pk=payment.pk)
        if (
            fresh.extra != payment.extra
            or fresh.state != Payment.NEW
            or not can_access_payment(request.user, fresh)
        ):
            return redirect("billing")
        if (
            "billing" in payment.extra
            and not purchasable_billings(request.user)
            .filter(pk=payment.extra["billing"])
            .exists()
        ):
            messages.error(
                request, _("This billing is unavailable for local checkout.")
            )
            return redirect("billing")
        return HttpResponseRedirect(payment.get_payment_url())

    def get(self, request, *args, **kwargs):
        if "do" in request.GET:
            return self.post(request, *args, **kwargs)
        if "payment" in request.GET:
            try:
                return self.handle_payment(request)
            except Payment.DoesNotExist:
                messages.error(request, _("No matching payment found."))
                return redirect("create-billing")
        return super().get(request, *args, **kwargs)

    def form_valid(self, form: BillingForm) -> HttpResponse:
        if not settings.PAYMENT_ENABLED:
            messages.error(self.request, _("Payments are temporarily inactive."))
            return redirect("create-billing")
        try:
            payment = form.create_payment(self.request.user)
        except ValidationError as exc:
            form.add_error(None, exc)
            if billing := form.cleaned_data.get("billing"):
                messages.error(self.request, exc.messages[0])
                return redirect(
                    reverse(
                        "create-billing",
                        query={
                            "billing": billing.pk,
                            "plan": form.cleaned_data["plan"].pk,
                        },
                    )
                )
            return self.form_invalid(form)
        return HttpResponseRedirect(payment.get_payment_url())

    def form_invalid(self, form):
        show_form_errors(self.request, form)
        return super().form_invalid(form)

    def get_context_data(self, **kwargs: object) -> dict[str, Any]:
        context = super().get_context_data(**kwargs)
        context["checkout_paused"] = settings.PAYMENT_CHECKOUT_PAUSED
        selected = self.request.GET
        target = selected.get("billing", "")
        if (
            self.request.method == "GET"
            and "do" not in selected
            and target
            and target.isdecimal()
            and len(target) <= 10
            and int(target) < 2**31
        ):
            protected = checkout_billings(self.request.user).filter(pk=target).first()
            if protected and not allows_local(protected):
                context.update(
                    billing=protected,
                    website_managed=True,
                    website_url=checkout_url(protected, self.request.user),
                    plans=[],
                )
                return context
        context["plans"] = list(Plan.objects.public(self.request.user))
        has_billing = purchasable_billings(self.request.user).exists()
        checkout = context["form"]
        if checkout.is_bound:
            # form_invalid already reported the errors. Render a fresh selector
            # without revalidating the submission or choosing another billing.
            selection = checkout
            form = ChooseBillingForm(
                self.request.user, initial={"billing": checkout.data.get("billing")}
            )
        else:
            query = self.request.GET
            data = query if "billing" in query or "plan" in query else None
            selection = form = ChooseBillingForm(self.request.user, data)

        invalid_billing = "billing" in selection.errors
        context["selected_plan"] = None
        if selection.is_bound:
            context["billing"] = selection.cleaned_data.get("billing")
            context["selected_plan"] = selection.cleaned_data.get("plan")
        else:
            context["billing"] = get_default_billing(self.request.user)
        if invalid_billing:
            context["plans"] = []
            if not checkout.is_bound:
                messages.error(
                    self.request, _("This billing is unavailable for local checkout.")
                )
        if has_billing and (invalid_billing or "upgrade" not in self.request.GET):
            context["choose_billing"] = form
        if context["billing"]:
            for plan in context["plans"]:
                plan.would_fit = context["billing"].in_display_limits(plan)
        return context
