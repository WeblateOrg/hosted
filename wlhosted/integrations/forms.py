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

import datetime as dt
import logging
from typing import TYPE_CHECKING, Any, cast

from django import forms
from django.conf import settings
from django.core.exceptions import ValidationError
from django.db import OperationalError, transaction
from django.utils import timezone
from django.utils.translation import gettext_lazy as _
from weblate.billing.models import (
    Billing,
    BillingEvent,
    Plan,
    get_payment_log_details,
)
from weblate.trans.defines import FULLNAME_LENGTH
from weblate.utils.validators import validate_fullname

from wlhosted.integrations.authority import allows_local
from wlhosted.integrations.models import (
    BillingSyncState,
    add_billing_owner,
    purchasable_billings,
)
from wlhosted.integrations.snapshots import (
    OutstandingPayment,
    SnapshotError,
    capture,
    deliver,
)
from wlhosted.integrations.utils import get_origin
from wlhosted.payments.models import Customer, Payment, date_format, get_period_delta

if TYPE_CHECKING:
    from weblate.auth.models import User

LOGGER = logging.getLogger(__name__)


def billing_customer(billing_id: int) -> Customer:
    customer_id = (
        BillingSyncState.objects.filter(pk=billing_id)
        .values_list("customer_id", flat=True)
        .first()
    )
    if customer_id:
        cached = Customer.objects.filter(pk=customer_id, origin=get_origin()).first()
        if cached is not None:
            return cached
    snapshot = capture(billing_id)
    if snapshot is None or snapshot.deleted:
        raise SnapshotError("Billing disappeared during checkout")
    customer_id = deliver(snapshot, checkout=True)
    if customer_id is None:
        raise SnapshotError("Checkout requires a registered billing")
    customer = Customer.objects.get(pk=customer_id)
    if customer.origin != get_origin():
        raise SnapshotError(
            f"Billing {billing_id} customer {customer_id} has incompatible origin {customer.origin!r}"
        )
    return customer


class EnsureHostedUserForm(forms.Form):
    email = forms.EmailField(label=_("E-mail"))
    full_name = forms.CharField(
        label=_("Full name"),
        max_length=FULLNAME_LENGTH,
        validators=[validate_fullname],
    )


class ChooseBillingForm(forms.Form):
    billing = forms.ModelChoiceField(
        queryset=Billing.objects.none(),
        label=_("Billing"),
        help_text=_("Choose the billing plan you want to update"),
        empty_label=_("Create new billing plan"),
        required=False,
    )
    plan = forms.ModelChoiceField(
        queryset=Plan.objects.public(), widget=forms.HiddenInput, required=False
    )

    def __init__(self, user: User, *args: Any, **kwargs: Any) -> None:  # noqa: ANN401 - forwarded Django form arguments
        super().__init__(*args, **kwargs)
        cast(
            "forms.ModelChoiceField", self.fields["billing"]
        ).queryset = purchasable_billings(user)


class BillingForm(ChooseBillingForm):
    plan = forms.ModelChoiceField(
        queryset=Plan.objects.public(), widget=forms.HiddenInput
    )
    period = forms.ChoiceField(
        choices=[("y", "y"), ("m", "m")], widget=forms.HiddenInput
    )
    extra_domain = forms.BooleanField(required=False, widget=forms.HiddenInput)

    def __init__(self, user: User, *args: Any, **kwargs: Any) -> None:  # noqa: ANN401 - forwarded Django form arguments
        super().__init__(user, *args, **kwargs)
        cast(
            "forms.ModelChoiceField", self.fields["plan"]
        ).queryset = Plan.objects.public(user)

    def clean(self) -> None:
        plan = self.cleaned_data.get("plan")
        period = self.cleaned_data.get("period")
        if not plan or not period:
            return
        if not plan.yearly_price and period == "y":
            raise ValidationError("Plan does not support yearly billing!")
        if not plan.price and period == "m":
            raise ValidationError("Plan does not support monthly billing!")

    def resolve_customer(self, user: User) -> tuple[Billing, Customer]:
        billing = self.cleaned_data["billing"]
        plan = self.cleaned_data["plan"]
        if billing is None:
            with transaction.atomic():
                billing = Billing.objects.create(
                    plan=plan, state=Billing.STATE_TERMINATED, paid=False
                )
                add_billing_owner(billing, user)
                billing.billinglog_set.create(event=BillingEvent.CREATED, user=user)
            self.cleaned_data["billing"] = billing
        try:
            customer = billing_customer(billing.pk)
        except OutstandingPayment as exc:
            raise ValidationError(
                _(
                    "An earlier payment for billing %(billing)s is still open. "
                    "Please contact support before starting another purchase."
                ),
                code="outstanding_payment",
                params={"billing": billing.pk},
            ) from exc
        except (SnapshotError, OperationalError, Customer.DoesNotExist) as exc:
            LOGGER.exception(
                "Cannot resolve Hosted customer for billing %s", billing.pk
            )
            raise ValidationError(
                _(
                    "Could not confirm the billing customer. Please retry this billing later."
                )
            ) from exc
        return billing, customer

    def create_payment(self, user: User) -> Payment:
        if settings.PAYMENT_CHECKOUT_PAUSED:
            raise ValidationError(_("New Hosted payments are temporarily paused."))
        if settings.PAYMENT_SNAPSHOT_ENABLED:
            billing, customer = self.resolve_customer(user)
        else:
            billing = self.cleaned_data["billing"]
        # Finish remote customer resolution before locking the billing. The
        # authorization queryset may use DISTINCT, so lock only the outer row.
        with transaction.atomic(), transaction.atomic(using="payments_db"):
            if billing is not None:
                try:
                    billing = Billing.objects.select_for_update().get(
                        pk=billing.pk,
                        pk__in=purchasable_billings(user),
                        payment_mode=Billing.PaymentMode.LOCAL,
                    )
                except Billing.DoesNotExist as error:
                    raise ValidationError(
                        _("You cannot purchase this billing plan.")
                    ) from error
            if not settings.PAYMENT_SNAPSHOT_ENABLED:
                customer = Customer.objects.get_or_create(
                    origin=get_origin(),
                    user_id=user.id,
                    defaults={"email": user.email or ""},
                )[0]
            return self.initiate_payment(user, billing, customer)

    @transaction.atomic
    def initiate_payment(
        self, user: User, billing: Billing | None, customer: Customer
    ) -> Payment:
        plan = self.cleaned_data["plan"]
        period = self.cleaned_data["period"]
        if billing is not None:
            billing = Billing.objects.select_for_update().get(pk=billing.pk)
            if (
                not allows_local(billing)
                or not purchasable_billings(user).filter(pk=billing.pk).exists()
                or (
                    settings.PAYMENT_SNAPSHOT_ENABLED
                    and not BillingSyncState.objects.select_for_update()
                    .filter(pk=billing.pk, customer_id=customer.pk, deleted=False)
                    .exists()
                )
            ):
                raise ValidationError(
                    _("This billing is unavailable for local checkout.")
                )
        extra = {
            "plan": plan.pk,
            "period": period,
        }
        if settings.PAYMENT_SNAPSHOT_ENABLED:
            extra["hosted_purchaser"] = user.pk
        if billing is not None:
            extra["billing"] = billing.pk
            try:
                invoice = billing.get_last_invoice_object()
            except IndexError:
                start_date = timezone.now()
            else:
                start_date = invoice.end + dt.timedelta(days=1)
        else:
            start_date = timezone.now()
        end_date = start_date + get_period_delta(period)

        description = f"Weblate hosting ({plan.name}) [{date_format(start_date)} - {date_format(end_date)}]"
        amount = plan.price if period == "m" else plan.yearly_price
        if self.cleaned_data["extra_domain"]:
            amount += 100
            description += " + Custom domain"
        payment = Payment.objects.create(
            amount=amount,
            description=description,
            recurring=self.cleaned_data["period"],
            customer=customer,
            extra=extra,
        )
        if billing is not None:
            billing.billinglog_set.create(
                event=BillingEvent.PAYMENT_INITIATED,
                summary=f"Payment initiated via {payment.pk}",
                details=get_payment_log_details(
                    payment.pk,
                    plan,
                    period,
                    automatic=False,
                    outcome="initiated",
                ),
                user=user,
            )
        return payment
